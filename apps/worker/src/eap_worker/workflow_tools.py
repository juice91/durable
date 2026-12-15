"""Workflows as tools in the worker; spec: eap_schemas.workflow_tools.

A spec's `workflow_tools` refs become model-visible tools `<name>(<the workflow's input schema>)`. A call starts the
workflow as a CHILD run of the agent run, with the machinery a `workflow` step uses (eap_worker.workflow_run): a `runs`
row of kind `workflow` (`RunStore.create_child_workflow_run`: parent_run_id = the agent run, parent_step_id = the tool
call id) and the child DBOS workflow `eap.workflow_run` whose workflow id is the child run id,
uuid5(`{run_id}:workflow_tool:{tool_call_id}`). So a crash resumes both and never starts a second child.

The call is made WORKFLOW-side, by `WorkflowToolsCapability.wrap_tool_execute`. Steps of one call, in order (a spec
without `workflow_tools` has none of them):

    eap.workflow_tool_resolve    depth, max-calls, workflow and input checks, the version resolved ONCE ('latest' or
                                 the pin) and the child run row created (idempotent: a re-executed step finds it)
    eap.append_event             workflow_tool:{call}:started    workflow_tool_started {child_run_id, ...}
    DBOS.start_workflow          child eap.workflow_run, SetWorkflowID(child) (`wait`: SetWorkflowTimeout)
    DBOS.getResult               `wait` only: the child's result (no queue slot, no polling)
    eap.workflow_tool_cancel     only after a timeout or cancel: the child's run tree is ended `run_cancelled`
    eap.append_event             workflow_tool:{call}:completed  workflow_tool_completed {child_run_id, status, ...}

`wait` returns `{run_id, status: completed|skipped, output}` (output bounded as an agent tool's); `background` returns
`{run_id, status: "started"}` right after the start. A refused call, a failed or cancelled child and a timeout are
model-visible tool errors (ToolFailed with a stable code), never a run failure, except a child with a write of unknown
outcome, which ends the caller `needs_attention` (eap_worker.child_outcome). Approvals and inputs inside the child
make it wait, and so the caller (inbox rows are the child's; the caller's run shows them as its own tree's).

Authorization: publishing the agent asked for `run` on the workflow (API); the child acts for the caller's person and,
with agent-bound grants enforced, gets the workflow's grants intersected with the calling agent run's
(eap_worker.grants).

Depth: the number of runs above the child, shared with `workflow` steps, at most EAP_WORKFLOW_MAX_DEPTH.

Crash points (crash.py): `after_workflow_tool_start` and `after_workflow_tool_result`, filtered by
`EAP_CRASH_EVENT_KEY` against `workflow_tool:{call}:started`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from typing import Any

from dbos import DBOS, SetWorkflowID, SetWorkflowTimeout
from pydantic_ai import RunContext, ToolFailed
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema
from sqlalchemy import text

from eap_run_store import CANCEL_EVENT_KEY, AgentMessageStore, ParentRunStopped, require_derived_run
from eap_run_store.sub_workflows import max_depth, referenced_specs, workflow_row, workflow_version
from eap_schemas.workflow_tools import (
    BACKGROUND,
    LATEST,
    WORKFLOW_TOOL_ARCHIVED,
    WORKFLOW_TOOL_CANCELLED,
    WORKFLOW_TOOL_DEPTH_EXCEEDED,
    WORKFLOW_TOOL_FAILED,
    WORKFLOW_TOOL_INPUT_INVALID,
    WORKFLOW_TOOL_MAX_CALLS,
    WORKFLOW_TOOL_NEEDS_PERSON,
    WORKFLOW_TOOL_NOT_PUBLISHED,
    WORKFLOW_TOOL_TIMEOUT,
    WORKFLOW_TOOL_UNKNOWN_WORKFLOW,
    WORKFLOW_TOOL_VERSION_NOT_FOUND,
    WorkflowToolRef,
    tool_parameters_schema,
    workflow_tool_child_run_id,
    workflow_tool_default_name,
)
from eap_schemas.run_ids import DERIVED_RUN_MISMATCH
from eap_worker.child_outcome import PATCH, child_unknown_step, unknown_child
from eap_worker.db_retry import DB_STEP_RETRY
from eap_worker import run_queue
from eap_worker.agent_tools import GRACE_SECONDS, bounded_output
from eap_worker.crash import crash_point
from eap_worker.dbos_private import DBOSAwaitedWorkflowCancelledError
from eap_worker.derived_runs import DERIVED_RUN_MESSAGE, adopting
from eap_worker.runtime import get_runtime

log = logging.getLogger("eap_worker.workflow_tools")

METADATA_KEY = "workflow_tool"  # ToolDefinition.metadata: the ref's index in spec.workflow_tools
MAX_DESCRIPTION_SNIPPET = 300
MAX_PARENT_WALK = 16
# The arguments are validated against the workflow's own input schema in the resolve step (a tool error the model reads).
ARGS_VALIDATOR = SchemaValidator(core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema()))


# --------------------------------------------------------------------------------- the toolset


def _read_targets(engine: Any, tenant_id: str, refs: tuple[WorkflowToolRef, ...]) -> list[dict[str, Any]]:
    """Per ref: {name, description, schema} of the target (its row's name; the pinned or latest version's description
    and input schema); None for what does not exist. Read inside get_tools."""
    out: list[dict[str, Any]] = []
    with engine.connect() as conn:
        for ref in refs:
            row = workflow_row(conn, tenant_id, ref.workflow_id)
            found = None
            if row is not None:
                found = workflow_version(
                    conn, tenant_id, ref.workflow_id, None if ref.version == LATEST else ref.version
                )
            spec = dict(found.spec) if found is not None else {}
            out.append({
                "name": None if row is None else row.name,
                "description": spec.get("description"),
                "schema": spec.get("input_schema"),
            })
    return out


def tool_definition(index: int, ref: WorkflowToolRef, target: dict[str, Any]) -> ToolDefinition:
    name = ref.name or workflow_tool_default_name(target.get("name"), ref.workflow_id)
    if ref.description:
        description = ref.description
    elif target.get("name") is None:
        description = "Run a workflow. That workflow is no longer available."
    else:
        description = f"Run the workflow '{target['name']}'."
        snippet = re.sub(r"\s+", " ", str(target.get("description") or "")).strip()
        if snippet:
            description += f" What it does: {snippet[:MAX_DESCRIPTION_SNIPPET]}"
    if ref.mode == BACKGROUND:
        description += (
            " It starts the workflow and returns a run reference at once; you are told how it ended later."
        )
    schema = tool_parameters_schema(target.get("schema") or {}) or {"type": "object"}
    return ToolDefinition(
        name=name, description=description, parameters_json_schema=schema,
        metadata={METADATA_KEY: index, "workflow_id": ref.workflow_id},
    )


class WorkflowToolsToolset(AbstractToolset[Any]):
    """The run's workflow tools. Built without I/O; names, descriptions and schemas are read inside the `get_tools`
    step (recorded, so a replay never reads them again). It never executes a call: WorkflowToolsCapability does."""

    def __init__(self, refs: tuple[WorkflowToolRef, ...]) -> None:
        self.refs = refs

    @property
    def id(self) -> str | None:
        return None

    @staticmethod
    def owns(tool_def: ToolDefinition) -> bool:
        return (tool_def.metadata or {}).get(METADATA_KEY) is not None

    def _tool(self, tool_def: ToolDefinition) -> ToolsetTool[Any]:
        return ToolsetTool(toolset=self, tool_def=tool_def, max_retries=1, args_validator=ARGS_VALIDATOR)

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        rt = get_runtime()
        targets = await asyncio.to_thread(_read_targets, rt.engine, ctx.deps.tenant_id, self.refs)
        defs = [tool_definition(i, ref, targets[i]) for i, ref in enumerate(self.refs)]
        return {d.name: self._tool(d) for d in defs}

    async def get_tool_for_tool_def(self, tool_def: ToolDefinition, ctx: RunContext[Any]) -> ToolsetTool[Any]:
        return self._tool(tool_def)  # no I/O: the recorded definition is all the hook needs

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]) -> Any:
        raise RuntimeError("a workflow tool is called by WorkflowToolsCapability, never by the toolset")


def workflow_toolset_for_run(spec: Any) -> WorkflowToolsToolset | None:
    refs = tuple(getattr(spec, "workflow_tools", ()) or ())
    return WorkflowToolsToolset(refs) if refs else None


# --------------------------------------------------------------------------------- steps


def _depth_of(rt: Any, tenant_id: str, run_id: str) -> int:
    """How many runs sit above `run_id` (0 for a top-level run), whatever linked them."""
    depth = 0
    current = rt.run_store.get_run(tenant_id, uuid.UUID(run_id)) or {}
    while current.get("parent_run_id") is not None and depth < MAX_PARENT_WALK:
        depth += 1
        current = rt.run_store.get_run(tenant_id, uuid.UUID(str(current["parent_run_id"]))) or {}
    return depth


def _never_waits(rt: Any, tenant_id: str, run_id: str) -> bool:
    """Whether the calling run is one that never waits for a person: an eval case, or inside a workflow loop body."""
    current = rt.run_store.get_run(tenant_id, uuid.UUID(run_id)) or {}
    for _ in range(MAX_PARENT_WALK):
        parent_id = current.get("parent_run_id")
        if parent_id is None:
            return False
        parent = rt.run_store.get_run(tenant_id, uuid.UUID(str(parent_id))) or {}
        if parent.get("kind") == "eval":
            return True
        if parent.get("kind") == "workflow" and "/" in str(current.get("parent_step_id") or ""):
            return True
        current = parent
    return False


def _asks_a_person(spec: Any) -> bool:
    """Whether a stored workflow spec (JSON) has an approval or input step at any depth."""
    steps = spec.get("steps") if isinstance(spec, dict) else None
    return any(
        isinstance(s, dict) and (s.get("type") in ("approval", "input") or _asks_a_person(s.get("body")))
        for s in steps or ()
    )


def _refusal(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


@DBOS.step(name="eap.workflow_tool_resolve", **DB_STEP_RETRY)
async def workflow_tool_resolve_step(
    run_id: str, tenant_id: str, tool_call_id: str, tool_name: str, workflow_id: str, version: str | int,
    max_calls: int, input_value: dict[str, Any], background: bool = False,
) -> dict[str, Any]:
    """Guards, version resolution and the child run row. Returns {"ok": False, "code", "message"} or {"ok": True,
    "child_run_id", "version", "version_id", "workflow_name", "input_json", "depth"}; checkpointed. A re-executed step
    (killed after the insert, before the checkpoint) finds the child row and reloads the version and input that row
    names, even if the workflow was archived since."""
    from eap_worker.workflow_run import _child_input_problem, canonical_json

    rt = get_runtime()
    child = workflow_tool_child_run_id(run_id, tool_call_id)

    def committed(row: dict[str, Any], depth: int) -> dict[str, Any]:
        with rt.engine.connect() as conn:
            workflow = workflow_row(conn, tenant_id, str(row["workflow_id"]))
            found = workflow_version(conn, tenant_id, str(row["workflow_id"]), row["workflow_version"])
        if found is None:
            return _refusal(WORKFLOW_TOOL_VERSION_NOT_FOUND, "The workflow version no longer exists.")
        return {
            "ok": True, "child_run_id": child, "version": found.version, "version_id": str(found.id),
            "workflow_name": None if workflow is None else workflow.name, "input_json": row["input"], "depth": depth,
        }

    def linked(found: dict[str, Any]) -> dict[str, Any]:
        """A background child whose end the caller is told of (eap_run_store.agent_messages); never one of an eval or
        loop run, which waits for nobody. Idempotent, and in the step that created the child."""
        if background and found.get("ok") and not _never_waits(rt, tenant_id, run_id):
            AgentMessageStore(rt.engine).link_child(tenant_id, run_id, child, child_workflow_id=workflow_id)
        return found

    def work() -> dict[str, Any]:
        depth = _depth_of(rt, tenant_id, run_id) + 1
        existing = rt.run_store.get_run(tenant_id, uuid.UUID(child))
        if existing is not None:
            require_derived_run(
                existing, kind="workflow", parent_run_id=run_id, parent_step_id=tool_call_id, workflow_id=workflow_id,
                input=canonical_json(input_value), **({} if version == LATEST else {"workflow_version": version}),
            )
            return linked(committed(existing, depth))
        cap = max_depth()
        if depth > cap:
            return _refusal(
                WORKFLOW_TOOL_DEPTH_EXCEEDED,
                f"Runs may be nested at most {cap} deep; this workflow would be level {depth}.",
            )
        with rt.engine.connect() as conn:
            workflow = workflow_row(conn, tenant_id, workflow_id)
            if workflow is None:
                return _refusal(WORKFLOW_TOOL_UNKNOWN_WORKFLOW, "The workflow no longer exists.")
            if workflow.archived:
                return _refusal(WORKFLOW_TOOL_ARCHIVED, "The workflow is archived.")
            calls = conn.execute(
                text(
                    "SELECT count(*) FROM runs WHERE tenant_id = :t AND parent_run_id = :r AND kind = 'workflow'"
                    " AND workflow_id = :w"
                ),
                {"t": tenant_id, "r": run_id, "w": workflow_id},
            ).scalar_one()
            if calls >= max_calls:
                return _refusal(
                    WORKFLOW_TOOL_MAX_CALLS,
                    f"{tool_name} was already called {calls} times in this run (the limit is {max_calls}).",
                )
            found = workflow_version(conn, tenant_id, workflow_id, None if version == LATEST else version)
            asks = found is not None and any(
                _asks_a_person(s) for s in [dict(found.spec), *referenced_specs(conn, tenant_id, dict(found.spec))]
            )
        if found is None:
            if version == LATEST:
                return _refusal(WORKFLOW_TOOL_NOT_PUBLISHED, "The workflow has no published version.")
            return _refusal(WORKFLOW_TOOL_VERSION_NOT_FOUND, f"The workflow has no version {version}.")
        if asks and _never_waits(rt, tenant_id, run_id):
            return _refusal(
                WORKFLOW_TOOL_NEEDS_PERSON,
                "The workflow waits for a person, which this run (an evaluation or a loop iteration) never does.",
            )
        problem = _child_input_problem(dict(found.spec), input_value)
        if problem is not None:
            return _refusal(WORKFLOW_TOOL_INPUT_INVALID, f"The arguments do not match the workflow's input: {problem}.")
        input_json = canonical_json(input_value)
        parent = rt.run_store.get_run(tenant_id, uuid.UUID(run_id)) or {}
        try:
            _, created = rt.run_store.create_child_workflow_run(
                tenant_id, workflow_id, found.version, input_json, uuid.UUID(child), run_id, tool_call_id,
                traceparent=parent.get("traceparent"),
            )
        except ParentRunStopped:
            return _refusal("run_cancelled", "The run was cancelled or has ended.")
        if not created:  # lost a race with a concurrent attempt: that row wins
            return linked(committed(rt.run_store.get_run(tenant_id, uuid.UUID(child)) or {}, depth))
        return linked({
            "ok": True, "child_run_id": child, "version": found.version, "version_id": str(found.id),
            "workflow_name": workflow.name, "input_json": input_json, "depth": depth,
        })

    return await asyncio.to_thread(
        adopting, work, run_id, tenant_id, _refusal(DERIVED_RUN_MISMATCH, DERIVED_RUN_MESSAGE)
    )


@DBOS.step(name="eap.workflow_tool_cancel", **DB_STEP_RETRY)
async def workflow_tool_cancel_step(tenant_id: str, child_run: str) -> dict[str, Any]:
    """End the cancelled child's run tree (`run_cancelled`, open approvals closed): the DBOS cancel left its rows
    `running`. Idempotent (RunStore.cancel_run_tree)."""
    rt = get_runtime()

    def work() -> dict[str, Any]:
        rt.event_log.append(
            tenant_id, uuid.UUID(child_run), CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "workflow_tool"}
        )
        result = rt.run_store.cancel_run_tree(tenant_id, uuid.UUID(child_run))
        return {"status": result.status, "unknown": "needs_attention" in result.statuses.values()}

    return await asyncio.to_thread(work)


# --------------------------------------------------------------------------------- the call


def _failed(code: str, message: str, run: str | None = None) -> ToolFailed:
    suffix = f" (run {run})" if run else ""
    return ToolFailed(f"[{code}] {message}{suffix}")


async def _stop_child(child: str) -> None:
    try:
        await DBOS.cancel_workflow_async(child, cancel_children=True)
    except Exception as exc:  # noqa: BLE001 - the run tree is ended below either way
        log.warning("workflow tool: child %s not cancelled (%s)", child, type(exc).__name__)


async def run_workflow_tool(
    ctx: RunContext[Any], call: ToolCallPart, tool_def: ToolDefinition, args: dict[str, Any]
) -> Any:
    """One workflow-tool call (see the module docstring). Raises ToolFailed for every outcome that is not a result."""
    from eap_worker.workflow import append_event_step
    from eap_worker.workflow_run import _CHILD_CANCELLED_CODES, CHILD_POLL_SECONDS, clock_step, workflow_run

    ref = ctx.deps.spec.workflow_tools[int((tool_def.metadata or {})[METADATA_KEY])]
    run_id, tenant_id = str(ctx.deps.run_id), ctx.deps.tenant_id
    call_id, name = call.tool_call_id, call.tool_name
    key = f"workflow_tool:{call_id}"

    async def completed(status: str, **data: Any) -> None:
        await append_event_step(
            run_id, tenant_id, f"{key}:completed", "workflow_tool_completed",
            {"tool_call_id": call_id, "tool_name": name, "status": status, **data},
        )

    found = await workflow_tool_resolve_step(
        run_id, tenant_id, call_id, name, ref.workflow_id, ref.version, ref.max_calls_per_run, dict(args),
        ref.mode == BACKGROUND,
    )
    if not found.get("ok"):
        await completed("refused", error_code=found["code"])
        raise _failed(found["code"], found["message"])
    child = found["child_run_id"]
    wait = ref.mode != BACKGROUND
    await append_event_step(
        run_id, tenant_id, f"{key}:started", "workflow_tool_started",
        {
            "tool_call_id": call_id, "tool_name": name, "workflow_id": ref.workflow_id,
            "workflow_name": found["workflow_name"], "version": found["version"], "child_run_id": child,
            "depth": found["depth"], "mode": ref.mode, "timeout_seconds": ref.timeout_seconds,
        },
    )
    started_at = await clock_step() if wait else 0.0  # recorded: a recovered caller waits only the time that is left
    timeout = SetWorkflowTimeout(ref.timeout_seconds) if wait else SetWorkflowTimeout(None)
    if wait:
        run_queue.link_child(child, run_id)
    with SetWorkflowID(child), timeout:
        await DBOS.start_workflow_async(workflow_run, child, tenant_id, found["version_id"], found["input_json"])
    crash_point("after_workflow_tool_start", event_key=f"{key}:started")
    if not wait:
        await completed("started", child_run_id=child)
        return {"run_id": child, "status": "started"}
    result: dict[str, Any] | None = None
    timed_out = cancelled = False
    # Awaited through the child's DBOS status, as a `workflow` step does: a child cancelled on its own may sit in a
    # `recv` (an approval inside it) for the whole poll interval, while its status says CANCELLED at once.
    handle = await DBOS.retrieve_workflow_async(child, existing_workflow=False)
    waiting = asyncio.ensure_future(handle.get_result(polling_interval_sec=CHILD_POLL_SECONDS))
    left = max(started_at + ref.timeout_seconds - time.time(), 0.0) + GRACE_SECONDS
    try:
        done, _ = await asyncio.wait({waiting}, timeout=left)
        if waiting in done:
            result = waiting.result()
        else:
            timed_out = True
    except DBOSAwaitedWorkflowCancelledError:  # the deadline, or a cancel of the child alone
        cancelled = True
    except Exception:  # the child's workflow ended in an error instead of returning
        if await DBOS.patch_async(PATCH) and await child_unknown_step(tenant_id, child):
            raise unknown_child(name, child) from None
        raise
    finally:
        if not waiting.done():
            waiting.cancel()
    if cancelled:
        timed_out = (await clock_step()) >= started_at + ref.timeout_seconds
    crash_point("after_workflow_tool_result", event_key=f"{key}:started")
    if timed_out or cancelled or result is None:
        await _stop_child(child)
        closed = await workflow_tool_cancel_step(tenant_id, child)
        outcome, code = ("timeout", WORKFLOW_TOOL_TIMEOUT) if timed_out else ("cancelled", WORKFLOW_TOOL_CANCELLED)
        await completed(outcome, child_run_id=child, error_code=code)
        if closed.get("unknown") and await DBOS.patch_async(PATCH):
            raise unknown_child(name, child)
        if timed_out:
            raise _failed(
                WORKFLOW_TOOL_TIMEOUT,
                f"The workflow did not finish within {ref.timeout_seconds} seconds and was cancelled.", child,
            )
        raise _failed(WORKFLOW_TOOL_CANCELLED, "The workflow run was cancelled.", child)
    status = str(result.get("status") or "failed")
    if status not in ("completed", "skipped"):
        child_code = str(result.get("error_code") or "internal_error")
        stopped = child_code in _CHILD_CANCELLED_CODES
        code = WORKFLOW_TOOL_CANCELLED if stopped else WORKFLOW_TOOL_FAILED
        await completed("cancelled" if stopped else "failed", child_run_id=child, error_code=code)
        if status == "needs_attention" and await DBOS.patch_async(PATCH):
            raise unknown_child(name, child)
        detail = str(result.get("error") or "the run did not complete")[:500]
        raise _failed(code, f"The workflow run {status}: {detail} ({child_code})", child)
    raw = result.get("output")
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        value = raw
    output, truncated = bounded_output(value)
    await completed(status, child_run_id=child, **({"truncated": True} if truncated else {}))
    return {"run_id": child, "status": status, "output": output}


class WorkflowToolsCapability(AbstractCapability[Any]):
    """Runs a workflow-tool call workflow-side (see the module docstring); every other tool passes through."""

    async def wrap_tool_execute(
        self, ctx: RunContext[Any], *, call: ToolCallPart, tool_def: ToolDefinition, args: Any, handler: Any
    ) -> Any:
        if not WorkflowToolsToolset.owns(tool_def):
            return await handler(args)
        return await run_workflow_tool(ctx, call, tool_def, args)

    @classmethod
    def get_serialization_name(cls) -> str | None:
        return None


__all__ = [
    "WorkflowToolsCapability",
    "WorkflowToolsToolset",
    "run_workflow_tool",
    "tool_definition",
    "workflow_toolset_for_run",
]
