"""The one guarded path of a tool call, for every caller.

Agent built-in tools (`GuardedFunctionToolset`), MCP tools (eap_worker.mcp), workflow tool steps and tool test
runs (eap_worker.tool_run) all call a tool through `guarded_call`, which does, in this order:

1. the secret names the call's arguments refer to, in the positions the tool's declaration resolves
   (`eap_schemas.secrets.SecretArguments`);
2. the grant check (eap_worker.grants): every name must be in the run's start-time set, checked before any
   value is read;
3. provenance-checked resolution: a reference is resolved only where its author wrote it (`authored`: a
   workflow step's published definition; None when the caller is the author, a person's tool run or a model's
   approved call). Anywhere else the text stays as it is;
4. the side-effect ledger, when the caller asks for it (`Ledger`): steps 2, 3 and 5 then run only for a newly
   reserved key, so a recovered call returns the stored result, or ends `needs_attention` when it may not be
   repeated;
5. the call;
6. redaction of the resolved values from the result and from any failure.

A refusal of the guard is one shape for every caller, the result `{"error": {"code", "message"}}` with
`permission_denied`, `secret_not_found` or `secret_unreadable`; nothing was called.

An agent's recorded arguments, approval cards, events and DBOS checkpoints hold references only. A reference a
model chose waits for a person's approval (`secrets_needing_approval`, eap_worker.capabilities) unless the
tool's declaration allows that argument.

What the ledger covers is decided by the declaration (`side_effect`, `external_idempotent`,
`repeatable_when`, `own_ledger`), never by a tool's name. A tool with `own_ledger` reserves its own row in an
agent run; a workflow step or tool run records it here like any other."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from pydantic_ai import ModelRetry, RunContext, ToolFailed
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import to_jsonable_python

from eap_runtime import SideEffectOutcomeUnknown, ToolRegistry, run_side_effect
from eap_schemas.mcp import MCP_TOOL_PREFIX
from eap_schemas.secrets import SecretArguments
from eap_secrets import SecretsError
from eap_secrets.redaction import redact, secret_variants
from eap_worker.crash import crash_point
from eap_worker.grants import PERMISSION_DENIED, denial_for_secrets, record_denial
from eap_worker.secret_refs import SECRET_NOT_FOUND, SecretRefNotFound, secret_store

log = logging.getLogger("eap_worker.guarded_call")

SECRET_UNREADABLE = "secret_unreadable"
# Where an author wrote references: (path, name) pairs, a path being the argument name and the keys and indexes
# below it.
Authored = Collection[tuple[tuple[Any, ...], str]]


@dataclass(frozen=True)
class ToolPolicy:
    """What the guard needs to know about a tool, from its declaration."""

    side_effect: bool = False
    external_idempotent: bool = False
    secrets: SecretArguments = field(default_factory=SecretArguments)
    repeatable_when: Mapping[str, Sequence[str]] = field(default_factory=dict)
    own_ledger: bool = False  # the tool reserves its own side-effect key for an agent run's call

    @classmethod
    def of(cls, registry: ToolRegistry, tool_id: str) -> ToolPolicy:
        meta = registry.get_metadata(tool_id)
        return cls(
            bool(meta.get("side_effect")), bool(meta.get("external_idempotent")),
            meta.get("secret_args") or SecretArguments(), meta.get("repeatable_when") or {},
            bool(meta.get("own_ledger")),
        )

    def needs_ledger(self, args: Mapping[str, Any]) -> bool:
        """Whether this call goes on the side-effect ledger: a side-effect tool, unless an argument's value
        makes the call safe to repeat."""
        return self.side_effect and not any(args.get(name) in values for name, values in self.repeatable_when.items())


# An MCP server's tool: nothing is known about it, so it has a side effect and may not be repeated.
MCP_POLICY = ToolPolicy(side_effect=True)


@dataclass(frozen=True)
class Ledger:
    store: Any  # eap_runtime.SideEffectStore
    key: str
    external_idempotent: bool = False
    # True: the row holds {"value": result} (any JSON result); False: the result is already a JSON object.
    wrap: bool = True
    # Runs after the call returned and before the row is completed (a crash point).
    called: Callable[[], None] | None = None


def agent_call_key(ctx: RunContext[Any], earlier: str, scope: str = "") -> str:
    """The side-effect key of an agent run's tool call: the run, the model request it came from and the call id,
    so a call id a provider reuses in a later response is another call; `scope` names a tool family's own row.
    It starts with the run id, which cancellation and scrubbing select rows by. A run recorded before this rule
    keeps `earlier`, the key it may already hold."""
    if not getattr(ctx.deps, "guarded_calls", False):
        return earlier
    key = f"{ctx.deps.run_id}:m{ctx.run_step - 1}:{ctx.tool_call_id}"
    return f"{key}:{scope}" if scope else key


def refusal(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def secret_lookup(engine: Any, tenant_id: str) -> Callable[[str], str | None]:
    """name -> the tenant's stored value or None (blocking), each name read once. A seam for tests."""
    if engine is None:
        from eap_worker.runtime import get_runtime

        engine = get_runtime().engine
    store = secret_store(engine)
    cache: dict[str, str | None] = {}

    def lookup(name: str) -> str | None:
        if name not in cache:
            cache[name] = store.resolve(tenant_id, name)
        return cache[name]

    return lookup


_VALUES: ContextVar[tuple[str, ...]] = ContextVar("eap_secret_values", default=())


def secret_values() -> tuple[str, ...]:
    """The secret values resolved into the arguments of the call in progress: for a tool that cuts, follows or
    reduces what comes back and must redact before it does."""
    return _VALUES.get()


class _Refused(Exception):
    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__()
        self.result = result


def _open(
    tenant_id: str, run_id: Any, policy: ToolPolicy, args: dict[str, Any], authored: Authored | None, engine: Any
) -> tuple[dict[str, Any], list[str]]:
    """`args` with the references that resolve replaced, and the values used (blocking). Raises _Refused."""
    allowed = None if authored is None else {(tuple(path), name) for path, name in authored}

    def may(name: str, path: tuple[Any, ...]) -> bool:
        return allowed is None or (path, name) in allowed

    names: set[str] = set()

    def collect(name: str, path: tuple[Any, ...]) -> None:
        if may(name, path):
            names.add(name)

    policy.secrets.substitute(args, collect)
    if not names:
        return args, []
    denial = denial_for_secrets(tenant_id, run_id, names)
    if denial is not None:
        record_denial(tenant_id, run_id, denial)
        raise _Refused(refusal(PERMISSION_DENIED, denial.message))
    used: list[str] = []
    try:
        lookup = secret_lookup(engine, tenant_id)

        def value(name: str, path: tuple[Any, ...]) -> str | None:
            if not may(name, path):
                return None
            found = lookup(name)
            if found is None:
                raise SecretRefNotFound(f"secret:{name}")
            used.append(found)
            return found

        return policy.secrets.substitute(args, value), used
    except SecretRefNotFound as exc:
        raise _Refused(refusal(SECRET_NOT_FOUND, f"{exc.ref} is not a stored secret")) from None
    except SecretsError:
        log.warning("secret reference could not be decrypted tenant=%s", tenant_id)
        raise _Refused(refusal(SECRET_UNREADABLE, "a referenced secret could not be read")) from None


def guarded_call(
    *,
    tenant_id: str,
    run_id: Any,
    policy: ToolPolicy,
    args: dict[str, Any],
    invoke: Callable[[dict[str, Any]], Any],
    authored: Authored | None = None,
    engine: Any = None,
    precheck: Callable[[], dict[str, Any] | None] | None = None,
    ledger: Ledger | None = None,
) -> Any:
    """One tool call through the guard (blocking; run it in a thread). `invoke(resolved_args)` calls the tool;
    `precheck` is a caller's own refusal, asked first (an MCP server the run may not use)."""

    def attempt() -> Any:
        try:
            refused = precheck() if precheck is not None else None
            if refused is not None:
                raise _Refused(refused)
            resolved, values = _open(tenant_id, run_id, policy, args, authored, engine)
        except _Refused as exc:
            return exc.result
        variants = secret_variants(values)
        token = _VALUES.set(tuple(values))
        try:
            result = invoke(resolved)
        except SideEffectOutcomeUnknown:
            raise
        except ModelRetry as exc:
            if not values:
                raise
            raise ModelRetry(redact(str(exc), variants)) from None
        except ToolFailed as exc:
            if not values:
                raise
            raise ToolFailed(redact(str(exc), variants)) from None
        except Exception as exc:  # noqa: BLE001 - scrubbed: the message may echo an argument
            message = str(exc)
            if redact(message, variants) != message:
                raise RuntimeError(f"{type(exc).__name__}: {redact(message, variants)}") from None
            raise
        finally:
            _VALUES.reset(token)
        if not values:
            return result
        return redact(to_jsonable_python(result, fallback=str), variants)

    if ledger is None:
        return attempt()

    def call() -> dict[str, Any]:
        try:
            value = attempt()
        except SideEffectOutcomeUnknown:  # a tool that lost its answer does not know the key
            raise SideEffectOutcomeUnknown(ledger.key) from None
        if ledger.called is not None:
            ledger.called()
        return {"value": to_jsonable_python(value, fallback=str)} if ledger.wrap else value

    stored, _performed = run_side_effect(
        ledger.store, ledger.key, call, external_idempotent=ledger.external_idempotent
    )
    return stored.get("value") if ledger.wrap else stored


async def guarded_agent_call(
    ctx: RunContext[Any],
    policy: ToolPolicy,
    tool_args: dict[str, Any],
    call: Callable[[dict[str, Any]], Awaitable[Any]],
    *,
    engine: Any = None,
) -> Any:
    """`call(args)` for an agent run's built-in tool, inside its call step. A call with no reference to resolve
    and nothing to record is `call` as it is."""
    ledger = None
    if getattr(ctx.deps, "guarded_calls", False) and policy.needs_ledger(tool_args) and not policy.own_ledger:
        if ctx.tool_call_id is None:
            raise ValueError("tool_call_id is required for a tool with a side effect")
        ledger = Ledger(
            ctx.deps.side_effects, agent_call_key(ctx, ""), policy.external_idempotent,
            called=lambda: crash_point("after_agent_tool_call"),
        )
    if ledger is None and not policy.secrets.names(tool_args):
        return await call(tool_args)
    loop = asyncio.get_running_loop()
    running: list[Any] = []

    def invoke(args: dict[str, Any]) -> Any:
        future = asyncio.run_coroutine_threadsafe(call(args), loop)
        running.append(future)
        return future.result()

    try:
        return await asyncio.to_thread(
            guarded_call, tenant_id=ctx.deps.tenant_id, run_id=getattr(ctx.deps, "run_id", None), policy=policy,
            args=tool_args, invoke=invoke, engine=engine, ledger=ledger,
        )
    except asyncio.CancelledError:
        for future in running:  # a cancelled run cancels the tool, as a direct call would
            future.cancel()
        raise


def secrets_needing_approval(registry: ToolRegistry, tool_name: str, args: Any) -> list[str]:
    """The secret names a model's call of `tool_name` would resolve that a person must approve first: those of an
    MCP tool or a built-in tool, outside the arguments its declaration allows."""
    if tool_name.startswith(MCP_TOOL_PREFIX):
        return MCP_POLICY.secrets.names_needing_approval(args)
    tool_id = registry.tool_id_for_name(tool_name)
    if tool_id is None:  # a control, management, platform or client tool: nothing is resolved into it
        return []
    return ToolPolicy.of(registry, tool_id).secrets.names_needing_approval(args)


class GuardedFunctionToolset(FunctionToolset[Any]):
    """The run's built-in tools (a FunctionToolset, so step layout and tool handling are unchanged), each
    called through the guard inside its call step."""

    engine: Any = None
    registry: ToolRegistry

    async def call_tool(
        self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]
    ) -> Any:
        tool_id = self.registry.tool_id_for_name(name)
        policy = ToolPolicy() if tool_id is None else ToolPolicy.of(self.registry, tool_id)

        async def call(args: dict[str, Any]) -> Any:
            return await super(GuardedFunctionToolset, self).call_tool(name, args, ctx, tool)

        return await guarded_agent_call(ctx, policy, tool_args, call, engine=self.engine)


def guarded_toolset(
    builtin: FunctionToolset[Any], registry: ToolRegistry, engine: Any
) -> GuardedFunctionToolset:
    """`builtin`'s tools in a GuardedFunctionToolset."""
    wrapped = GuardedFunctionToolset(list(builtin.tools.values()))
    wrapped.registry = registry
    wrapped.engine = engine
    return wrapped


__all__ = [
    "Authored",
    "GuardedFunctionToolset",
    "Ledger",
    "MCP_POLICY",
    "SECRET_NOT_FOUND",
    "SECRET_UNREADABLE",
    "ToolPolicy",
    "agent_call_key",
    "guarded_agent_call",
    "guarded_call",
    "guarded_toolset",
    "refusal",
    "secret_lookup",
    "secret_values",
    "secrets_needing_approval",
]
