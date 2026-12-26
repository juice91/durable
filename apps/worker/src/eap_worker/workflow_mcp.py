"""The call of a workflow's `mcp_tool` step: one tool of a registered MCP server, with the step's own arguments.

One durable step, `eap.workflow_mcp_call`, through the guard every tool call uses (eap_worker.guarded_call):

1. the side-effect ledger, unless the published pin says the tool is read-only: `{run_id}:{step_id}` (in a loop body
   `{run_id}:{scope}:{step_id}`), never repeated when the outcome is unknown;
2. the server is loaded by the pinned id (a rename is harmless) and the run's grant for it is checked;
3. secret references the published input writes are checked against the grants and resolved;
4. one MCP session on the agent runs' transport (eap_worker.mcp): list, compare the tool's schema hash with the pin,
   check the resolved arguments, call once. Nothing is retried after the request may have been sent.

The step answers `{"output": ...}` or `{"error": {"code", "message"}}`; the workflow turns the latter into the step's
failure (or keeps it under `on_error: continue`). A message names the server, the tool, argument paths and codes,
never a value or anything the server said. Crash points `before_mcp_tool_call` (after the reservation, before the
request) and `after_mcp_tool_call` (after the answer, before it is recorded), filtered by
`step:{step_id}:call` (`loop:{S}:step:{step_id}:call` in a loop body)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

import anyio
from dbos import DBOS
from eap_observability import log_failure
from eap_run_store import PostgresSideEffectStore
from eap_runtime import SideEffectOutcomeUnknown
from eap_schemas import McpToolRef
from eap_schemas.workflow_scope import parse_scope, scoped_event_key, scoped_guard_key
from eap_secrets.outbound import OutboundPolicy
from eap_secrets.redaction import redact, result_content, secret_variants

from eap_worker.crash import crash_point
from eap_worker.grants import PERMISSION_DENIED, denial_for_server, record_denial
from eap_worker.guarded_call import MCP_POLICY, Authored, Ledger, ToolPolicy, guarded_call, refusal, secret_values
from eap_worker.mcp import (
    McpServerConn,
    McpToolUnavailable,
    _definite_rejection,
    _session,
    _unknown_code,
    argument_check,
    ensure_managed_running,
    failure_code,
    load_servers,
    server_name,
    timeout_s,
)
from eap_worker.mcp_listing import pinnable
from eap_worker.runtime import get_runtime

log = logging.getLogger("eap_worker.mcp")

# What `load_servers` refuses -> the step's code; anything else is `mcp_server_unavailable`.
_LOAD_CODES = {
    "server_not_found": "mcp_server_not_found",
    "server_disabled": "mcp_server_disabled",
    "secret_not_found": "secret_not_found",
    "secret_unreadable": "secret_unreadable",
}


def _unavailable(server: str, code: str) -> dict[str, Any]:
    return refusal("mcp_server_unavailable", f"MCP server {server} could not be used ({code}); nothing was called")


async def _call(
    conn: McpServerConn, tenant_id: str, run_id: str, tool: str, pin: dict[str, Any], args: dict[str, Any],
    key: str, crash_key: str,
) -> dict[str, Any]:
    """One session: check the tool against the pin, then call it once."""
    engine = get_runtime().engine
    what = f"MCP tool {conn.name}/{tool}"
    try:
        await ensure_managed_running(engine, tenant_id, conn, tool)
    except McpToolUnavailable as exc:
        return _unavailable(conn.name, exc.code)
    timeout = timeout_s()
    statuses: list[int] = []
    sent = False
    result: Any = None
    answer: dict[str, Any] | None = None

    def failed(message: str, exc: BaseException, code: str) -> None:
        log_failure(log, message, exc, code=code, run_id=run_id, tenant_id=tenant_id, server=conn.name, tool=tool)

    try:
        with anyio.fail_after(timeout):
            async with _session(conn, OutboundPolicy.from_env(), timeout, statuses) as client:
                listed = {t.name: t for t in await client.list_tools()}
                answer = _refused_before_the_call(listed.get(tool), what, pin, args)
                if answer is None:
                    crash_point("before_mcp_tool_call", event_key=crash_key)
                    sent = True
                    result = await client.call_tool_mcp(tool, args)
                    crash_point("after_mcp_tool_call", event_key=crash_key)
                    # The server's own values, this call's and those the run used earlier.
                    values = await asyncio.to_thread(secret_values)
                    variants = secret_variants([*conn.headers.values(), *conn.secret_values, *values])
                    answer = _answer(result, what, variants)
    except Exception as exc:  # noqa: BLE001 - reduced to a stable code
        if answer is None:
            if not sent:
                code = failure_code(exc, statuses[0] if statuses else None)
                failed("mcp tool call failed", exc, code)
                return _unavailable(conn.name, code)
            if result is None and _definite_rejection(exc):
                failed("mcp tool call rejected", exc, "call_rejected")
                return refusal("mcp_call_rejected", f"{what}: the server rejected the request; nothing was executed")
            code = "result_unusable" if result is not None else _unknown_code(exc)
            failed("mcp tool call failed", exc, code)
            if not pin["read_only"]:
                raise SideEffectOutcomeUnknown(key) from None
            return refusal("mcp_call_failed", f"{what} failed after the request was sent ({code})")
        failed("mcp session close failed", exc, "close_failed")  # the answer arrived: keep it
    return answer


def _refused_before_the_call(
    found: Any, what: str, pin: dict[str, Any], args: dict[str, Any]
) -> dict[str, Any] | None:
    if found is None:
        return refusal("mcp_tool_not_found", f"{what}: the server has no such tool any more; nothing was called")
    if pinnable(found).schema_hash != pin["schema_hash"]:
        return refusal(
            "mcp_tool_changed",
            f"{what}: the server changed the tool since this version was published; nothing was called."
            " Check the step's input and publish again",
        )
    if problems := argument_check(pinnable(found).input_schema)(args):
        return refusal("tool_input_invalid", f"{what}: {'; '.join(problems)}; nothing was called")
    return None


def _answer(result: Any, what: str, variants: Sequence[str]) -> dict[str, Any]:
    """The server's answer as the step's output: structured content, else its text blocks as one string; secrets
    scrubbed and bounded. An error result keeps no body: its text is the server's and may quote anything."""
    if result.is_error:
        return refusal("mcp_tool_error", f"{what}: the server reported that the call failed (details are withheld)")
    content = result_content(result, variants)
    if result.structured_content is None and isinstance(content, list):
        content = redact("\n".join(part for part in content if isinstance(part, str)), variants)
    return {"output": content}


def call_mcp_tool(
    run_id: str, tenant_id: str, tool: str, pin: dict[str, Any], args: dict[str, Any], *, key: str, crash_key: str,
    loop: asyncio.AbstractEventLoop, authored: Authored,
) -> dict[str, Any]:
    """The guarded call (blocking; run it in a thread)."""
    rt = get_runtime()
    conns: list[McpServerConn] = []

    def usable_server() -> dict[str, Any] | None:
        name = server_name(rt.engine, tenant_id, pin["server_id"])
        if name is None:
            return refusal("mcp_server_not_found", "the MCP server this version was published for no longer exists")
        try:
            conn = load_servers(rt.engine, tenant_id, [McpToolRef(server=name, tool=tool)])[name]
        except McpToolUnavailable as exc:
            if exc.code not in _LOAD_CODES:
                return _unavailable(name, exc.code)
            return refusal(_LOAD_CODES[exc.code], f"MCP server {name} cannot be used ({exc.code}); nothing was called")
        denial = denial_for_server(tenant_id, run_id, conn.server_id, name)
        if denial is not None:
            record_denial(tenant_id, run_id, denial)
            return refusal(PERMISSION_DENIED, denial.message)
        conns.append(conn)
        return None

    def invoke(resolved: dict[str, Any]) -> dict[str, Any]:
        return asyncio.run_coroutine_threadsafe(
            _call(conns[0], tenant_id, run_id, tool, pin, resolved, key, crash_key), loop
        ).result()

    ledger = None
    if not pin["read_only"]:
        ledger = Ledger(PostgresSideEffectStore(rt.engine, tenant_id, run_id=run_id), key, wrap=False)
    policy = ToolPolicy(side_effect=not pin["read_only"], secrets=MCP_POLICY.secrets)
    return guarded_call(
        tenant_id=tenant_id, run_id=run_id, policy=policy, args=args, invoke=invoke, authored=authored,
        engine=rt.engine, precheck=usable_server, ledger=ledger,
    )


@DBOS.step(name="eap.workflow_mcp_call", retries_allowed=False)
async def workflow_mcp_call_step(
    run_id: str, tenant_id: str, step_id: str, tool: str, pin: dict[str, Any] | None, args: dict[str, Any],
    scope_text: str = "", authored: list[list[Any]] | None = None,
) -> dict[str, Any]:
    """`{"output"}` or `{"error"}`. `pin` is the published step's; without one nothing is called. `authored`
    (workflow_eval.authored_references of the published input): the only secret references that resolve."""
    if pin is None:
        return refusal("mcp_tool_not_pinned", "this version records no schema for the tool; publish the workflow again")
    scope = parse_scope(scope_text)
    loop = asyncio.get_running_loop()
    return await asyncio.to_thread(
        call_mcp_tool, run_id, tenant_id, tool, pin, args,
        key=scoped_guard_key(run_id, scope, step_id), crash_key=scoped_event_key(scope, step_id, "call"), loop=loop,
        authored=[(tuple(path), name) for path, name in authored or ()],
    )


__all__ = ["call_mcp_tool", "workflow_mcp_call_step"]
