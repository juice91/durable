"""The operations capability (`operations.propose`, docs/agents/supervision.md, "Operations as cards"): an agent that lists
it proposes a change to the platform and a person decides on a card.

Two tools. `operations__find(query)` lists what this run may propose, with each operation's arguments (a read through
`POST /api/v1/agent-operations/find`). `operations__propose(operation, args, why)` is the registry tool of the capability:
the card itself is written by the API from facts it reads (`assess`, the recorded step `eap.operation_assess` that
`SpecCapability` runs before the call, see eap_worker.capabilities), so the call always waits for a person; when the body
runs, a person has decided, and it reads the minimal result (`/result`): a status, a code, a platform message and ids,
never an object or a value.

Both go through the client of `eap_worker.workflow_management` with the run's own token."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

from dbos import DBOS
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema

from eap_runtime import RunDeps, run_side_effect
from eap_schemas.operations import FIND_TOOL, LEASE_SECONDS, OPERATIONS_TOOL_ID, PROPOSE_TOOL
from eap_worker import workflow_management as api
from eap_worker.guarded_call import agent_call_key

OPERATIONS_PATH = "/api/v1/agent-operations"
POLL_SECONDS = 2.0  # how often a result still being made is read again (decision P6)
WAIT_SECONDS = LEASE_SECONDS + 10  # past the lease the API answers `outcome_unknown` for good
UNKNOWN_SENTENCE = "check the current state before proposing again"

_ANY_ARGS = SchemaValidator(core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema()))


async def call_operations(
    tenant_id: str, run_id: str, path: str, args: dict[str, Any], tool_call_id: str | None = None
) -> dict[str, Any]:
    """One operations call as the run: the API's answer, or `{"error": {code, message}}`."""
    return await api.call_api(tenant_id, run_id, path, args, tool_call_id, path_prefix=OPERATIONS_PATH)


# ------------------------------------------------------------------------------------------- find


class _Find(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(default=None, max_length=200, description="a word to narrow the list, such as publish")


class OperationsToolset(AbstractToolset[Any]):
    """`operations__find`: a read, never a card. (`operations__propose` is a registry tool, see `register_operations_tools`.)"""

    @property
    def id(self) -> str | None:
        return None  # always inside the run's DynamicToolset, which carries the durable id

    @property
    def names(self) -> frozenset[str]:
        return frozenset({FIND_TOOL})

    def owns(self, name: str) -> bool:
        return name in self.names

    def _tool(self, tool_def: ToolDefinition) -> ToolsetTool[Any]:
        return ToolsetTool(toolset=self, tool_def=tool_def, max_retries=1, args_validator=_ANY_ARGS)

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        return {FIND_TOOL: self._tool(ToolDefinition(
            name=FIND_TOOL, parameters_json_schema=_Find.model_json_schema(),
            description=(
                "The operations you may propose to a person as a card, each with its id, the tier it asks and its "
                "arguments. Call it before operations__propose. It changes nothing."
            ),
        ))}

    async def get_tool_for_tool_def(self, tool_def: ToolDefinition, ctx: RunContext[Any]) -> ToolsetTool[Any]:
        if not self.owns(tool_def.name):
            raise KeyError(tool_def.name)
        return self._tool(tool_def)

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]) -> Any:
        return await call_operations(ctx.deps.tenant_id, str(ctx.deps.run_id), "find", tool_args, ctx.tool_call_id)


def operations_toolset_for_run(spec: Any) -> OperationsToolset | None:
    """The find tool for a run whose spec has the capability, else None (every other run's toolset is unchanged)."""
    return OperationsToolset() if OPERATIONS_TOOL_ID in spec.tools else None


# ------------------------------------------------------------------------------------------- the card


def is_proposal(spec: Any, tool_name: str) -> bool:
    """True for a call to `operations__propose` of a spec that has the capability: it always waits for a person."""
    return tool_name == PROPOSE_TOOL and OPERATIONS_TOOL_ID in getattr(spec, "tools", ())


@DBOS.step(name="eap.operation_assess")
async def operation_assess_step(tenant_id: str, run_id: str, args: dict[str, Any], tool_call_id: str) -> dict[str, Any]:
    """Ask the API to write and store the card of one proposal (recorded, so a replay takes the same path and the API
    is asked once). A card answers `{status: card, card_hash, summary, proposal_id}`; a refusal `{status: refused, code,
    message}`, which the call then reads back from `/result`. An error answer is recorded as a refusal: the model reads
    why, and nothing waits for a person."""
    answer = await call_operations(tenant_id, run_id, "assess", args, tool_call_id)
    error = answer.get("error")
    if isinstance(error, dict):
        return {"status": "refused", "code": str(error.get("code") or "error"), "message": str(error.get("message") or "")[:600]}
    return answer


# A refusal the assess step recorded, kept for the call's body: an error answer of `/assess` leaves no proposal row, so
# `/result` would only say `not_found`. The capability sets it after the (recorded) step answers, in the same pass in
# which the call then runs; a replay sets it again from the recorded answer. Small and bounded: a run that never reaches
# the body leaves one entry behind.
_REFUSALS: dict[tuple[str, str], dict[str, Any]] = {}
_MAX_REFUSALS = 256


def remember_refusal(run_id: str, tool_call_id: str, answer: dict[str, Any]) -> None:
    if len(_REFUSALS) >= _MAX_REFUSALS:
        _REFUSALS.pop(next(iter(_REFUSALS)))
    _REFUSALS[(run_id, tool_call_id)] = answer


# When a card stops being answerable (epoch seconds), as the assess step recorded it: the approval wait ends no later
# (a tier 3 card lasts an hour in an agent whose approvals last a day). Set in the same pass as a refusal is, from the
# recorded answer, so a replay sets it again; an answer recorded before the field existed sets nothing and the call
# keeps the agent's timeout. Bounded like `_REFUSALS`.
_EXPIRIES: dict[tuple[str, str], float] = {}


def remember_expiry(run_id: str, tool_call_id: str, answer: dict[str, Any]) -> None:
    stamp = answer.get("expires_at")
    if not isinstance(stamp, str):
        return
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if len(_EXPIRIES) >= _MAX_REFUSALS:
        _EXPIRIES.pop(next(iter(_EXPIRIES)))
    _EXPIRIES[(run_id, tool_call_id)] = when.timestamp()


def card_expiry(run_id: str, tool_call_id: str) -> float | None:
    """The epoch second the card of this call expires, or None (not a card, or recorded without one)."""
    return _EXPIRIES.get((run_id, tool_call_id))


# ------------------------------------------------------------------------------------------- the tool


def _minimal(answer: dict[str, Any]) -> dict[str, Any]:
    """What the run reads: status, code, message, ids. Nothing else of the API's answer reaches the model."""
    out: dict[str, Any] = {"status": answer.get("status"), "code": answer.get("code"), "message": answer.get("message")}
    ids = answer.get("ids")
    if isinstance(ids, dict) and ids:
        out["ids"] = ids
    if out["status"] == "outcome_unknown" and UNKNOWN_SENTENCE not in str(out["message"] or "").lower():
        out["message"] = f"{out['message'] or 'The outcome is not known.'} {UNKNOWN_SENTENCE.capitalize()}."
    return out


def _read_result(loop: asyncio.AbstractEventLoop, tenant_id: str, run_id: str, call_id: str) -> dict[str, Any]:
    """The proposal's result, read again while the change is still being made (or the platform did not answer) until
    `WAIT_SECONDS`; the last answer then. `outcome_unknown` is final: it is returned, never read again."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        answer = asyncio.run_coroutine_threadsafe(call_operations(tenant_id, run_id, "result", {}, call_id), loop).result()
        waiting = answer.get("status") == "pending" or "error" in answer
        if not waiting or time.monotonic() >= deadline:
            return answer
        time.sleep(POLL_SECONDS)


async def operations_propose(ctx: RunContext[RunDeps], operation: str, args: dict[str, Any], why: str) -> dict[str, Any]:
    """Propose a change to the platform as a card. A person decides on it; you only propose, and nothing happens before they
    approve. Returns what became of it: status (succeeded, failed, refused or outcome_unknown), a code, a message and
    ids. On refused read the message and change your proposal, or tell the person it is theirs to do in Studio; on
    outcome_unknown check the current state before proposing again."""
    if ctx.tool_call_id is None:
        raise ValueError("tool_call_id is required for an operation proposal")
    tenant_id, run_id, call_id = ctx.deps.tenant_id, str(ctx.deps.run_id), ctx.tool_call_id
    key = agent_call_key(ctx, f"operations:{run_id}:{call_id}", "operations")
    loop = asyncio.get_running_loop()
    refused = _REFUSALS.pop((run_id, call_id), None)

    def read() -> dict[str, Any]:
        if refused is not None:  # the platform's own refusal, as the assess step recorded it
            return _minimal(refused)
        found = _read_result(loop, tenant_id, run_id, call_id)
        if "error" in found:  # the platform did not answer in time: said plainly, and recorded as such
            error = found["error"] if isinstance(found["error"], dict) else {}
            return {"status": "outcome_unknown", "code": str(error.get("code") or "unavailable"),
                    "message": f"The platform did not answer. {UNKNOWN_SENTENCE.capitalize()}."}
        return _minimal(found)

    # Reading a result changes nothing, so a call interrupted in the middle of it is read again, not "unknown".
    result, _performed = await asyncio.to_thread(run_side_effect, ctx.deps.side_effects, key, read, external_idempotent=True)
    return result


def register_operations_tools(registry: Any) -> None:
    from eap_schemas.tools import TOOL_DECLARATIONS

    registry.register(TOOL_DECLARATIONS[OPERATIONS_TOOL_ID], operations_propose)


__all__ = [
    "OperationsToolset", "call_operations", "is_proposal", "operation_assess_step", "operations_propose", "operations_toolset_for_run",
    "card_expiry", "register_operations_tools", "remember_expiry", "remember_refusal",
]
