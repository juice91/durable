"""The workflow management capability (`workflows.manage`, docs/agents/supervision.md): an agent that lists it drafts,
validates, publishes and runs workflows and manages their schedules with the `workflows__*` tools.

It reuses the Architect's authoring: a draft is written in the Architect's workflow format, compiled by
`compile_workflow` against the tenant's allowlist (`architect_allowlist`), and the step kinds are the Architect's. What
differs is who writes: every operation goes to the API (`POST /api/v1/agent-workflows/{action}`) with the run's token, so
the API authorises it as the principal of the run, scopes it to the tenant, audits it and enforces the approval policy.
The worker holds no rule of its own about what needs approval: before a publish, an activation or a `run_now`,
`SpecCapability` asks the API (the recorded step `eap.workflow_assess`) and raises the ordinary tool approval when it
says so; the action itself is checked by the API again against the recorded decision, so a worker or a model that skipped
the question is refused.

Environment: `EAP_API_INTERNAL_URL` and `EAP_SECRETS_KEY`, as for the Architect's control bridge.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Callable
from typing import Any, Literal

import httpx2
from dbos import DBOS
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import RunContext, ToolFailed
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema

from eap_observability import log_failure
from eap_run_store.run_tokens import mint_run_token, signing_key
from eap_runtime import RunDeps, SideEffectOutcomeUnknown, run_side_effect
from eap_worker.guarded_call import agent_call_key
from eap_schemas.agent_tools import AgentToolRef, agent_tool_child_run_id
from eap_schemas.architect import (
    ARCHITECT_HANDOFF_TOOL_IDS,
    ArchitectWorkflowSpec,
    compile_workflow,
)
from eap_schemas.supervision import (
    WORKFLOW_MANAGEMENT_TOOL_ID,
    WORKFLOW_MANAGEMENT_TOOL_PREFIX,
    effective_supervision,
)

log = logging.getLogger("eap_worker.workflow_management")

API_URL_ENV = "EAP_API_INTERNAL_URL"
API_PATH = "/api/v1/agent-workflows"
CALL_TIMEOUT_S = 60.0
UNAVAILABLE = "management_unavailable"
ASK_ARCHITECT = "ask_architect"
HANDOFF_TIMEOUT_S = 600  # the Architect's child run
HANDOFF_MAX_CALLS = 3  # hand-offs of one run
HANDOFF_EVENT_FIELD = "handoff_workflow"  # on the caller's `agent_tool_started`: the one workflow the child saves
HANDOFF_AGENTS_FIELD = "handoff_agents"  # beside it: `{create, edit}`, the agents the child may write (the API decides)

_ANY_ARGS = SchemaValidator(core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema()))


def error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


# ------------------------------------------------------------------------------------------- the tools


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _None(_Args):
    pass


class _Workflow(_Args):
    workflow_id: str = Field(description="the workflow's id, from list")


class _Publish(_Workflow):
    publish_agents: bool = Field(
        default=False,
        description="also publish the draft agents the workflow runs that have no published version; a person approves it",
    )


class _Runs(_Workflow):
    status: list[Literal["queued", "running", "waiting_approval", "completed", "skipped", "failed", "needs_attention"]] | None = None
    since: str | None = Field(default=None, description="only runs created at or after this ISO 8601 time")
    limit: int = Field(default=20, ge=1, le=50)


class _Run(_Args):
    run_id: str = Field(description="a workflow run's id, from runs")


class _AskArchitect(_Workflow):
    problem: str = Field(min_length=1, max_length=2000, description="what is wrong with the workflow, in your words")
    run_id: str | None = Field(default=None, description="the failed run that shows it, from runs; else the latest failure")
    confirm: bool = Field(default=False, description="true only after the person agreed to replace changes you did not make")


class _SaveDraft(_Args):
    spec: ArchitectWorkflowSpec = Field(description="the whole workflow; step kinds as workflows__manage describes them")
    workflow_id: str | None = Field(default=None, description="the workflow whose draft this replaces; leave out for a new one")
    confirm: bool = Field(default=False, description="true only after the person agreed to replace changes you did not make")


class _RunNow(_Workflow):
    input: dict[str, Any] = Field(default_factory=dict)


class _ScheduleList(_Args):
    workflow_id: str | None = None


class _ScheduleCreate(_Workflow):
    name: str
    cron: str = Field(description="5 fields: minute hour day month weekday")
    timezone: str = Field(default="UTC", description="IANA name")
    input: dict[str, Any] = Field(default_factory=dict, description="fits the published workflow's input_schema")


class _Schedule(_Args):
    schedule_id: str


_APPROVAL = " Waits for a person's approval when this agent's supervision settings, or a widening change, ask for it."
# action -> (arguments, whether it changes something, description)
_TOOLS: dict[str, tuple[type[_Args], bool, str]] = {
    "list": (_None, False, "The tenant's workflows you may see; `mine` marks the ones you created."),
    "get": (_Workflow, False, "One workflow: its draft, its published version and whether the draft has pending changes."),
    "runs": (_Runs, False, "Recent runs of one workflow, newest first: status, times and, for a failed one, the failing "
                          "step, its error_code, a short error and `classification` (the platform's: model_provider, "
                          "external_service, platform, workflow_definition, approval_or_input or unknown). `summary`: "
                          "failures in 24 h and 7 days, consecutive failures and whether they are of one class. Report "
                          "model_provider, external_service and platform failures as they are: changing the workflow "
                          "cannot fix them."),
    "run_detail": (_Run, False, "One workflow run: its step timeline with each step's status, error_code, short error and "
                                "classification (no step inputs or outputs)."),
    "ask_architect": (_AskArchitect, True, "Hand a problem in a workflow's definition to the Architect: it saves a fixed "
                                           "draft, drafting any agent the fix needs, and publishes nothing. Use it only "
                                           "for a workflow_definition problem. "
                                           "Never for model_provider, external_service or platform failures (it is "
                                           "refused): report those to the person as they are. Returns what changed, the "
                                           "agents it drafted and next_step, what has to happen: tell the person that, "
                                           "with its links. When it returns publish_card, tell the person what changed "
                                           "and call publish with the card's args; a person decides on its card."),
    "save_draft": (_SaveDraft, True, "Create a workflow draft, or replace the draft of workflow_id. A draft is not live."),
    "validate": (_Workflow, False, "Check the draft as a publish would, publishing nothing: errors, warnings, and whether "
                                   "publishing would need approval and why."),
    "publish": (_Publish, True, "Publish the draft as the next version, live for every run." + _APPROVAL + " When the "
                                "draft runs agents that have no published version (agent_not_published), pass "
                                "publish_agents: true: the same card publishes them with the workflow, and a person "
                                "always decides it."),
    "run_now": (_RunNow, True, "Start one run of the latest published version now." + _APPROVAL),
    "schedule_list": (_ScheduleList, False, "Schedules (of one workflow when workflow_id is given)."),
    "schedule_create": (_ScheduleCreate, True, "Create an active schedule: the workflow then runs by itself." + _APPROVAL),
    "schedule_pause": (_Schedule, True, "Pause a schedule."),
    "schedule_resume": (_Schedule, True, "Resume a paused schedule." + _APPROVAL),
    "schedule_delete": (_Schedule, True, "Delete a schedule."),
}


# A call of these that got no answer may have run, and repeating it starts another run: its outcome is unknown. Every
# other write sets a state again (publish, pause, resume, delete), leaves a draft that runs nothing (save_draft), or is
# refused when repeated (schedule_create: a workflow's schedule names are unique), so it keeps an ordinary result.
STARTS_A_RUN = frozenset({"run_now"})
# Errors raised before a byte of the request can have left.
_NOT_SENT = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout, httpx2.InvalidURL, httpx2.UnsupportedProtocol)
# Statuses that say nothing of whether the call ran (any other is the API's own answer).
_NO_ANSWER_STATUSES = frozenset({500, 502, 504})


# ------------------------------------------------------------------------------------------- the client


def _default_client(base_url: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(base_url=base_url, timeout=CALL_TIMEOUT_S, trust_env=False)


# `(base url) -> an async HTTP client`; replaced in tests.
_client_factory: Callable[[str], Any] = _default_client


async def call_api(
    tenant_id: str, run_id: str, path: str, args: dict[str, Any], tool_call_id: str | None = None,
    path_prefix: str = API_PATH, unknown_key: str | None = None,
) -> dict[str, Any]:
    """One management call as the run: the API's result, or `{"error": {code, message}}` (a refusal keeps its code).
    `path_prefix`: the API area; the operations capability (`eap_worker.operations_tools`) shares this client.
    `unknown_key` (the side-effect key of a call that must not be repeated): an answer that is lost after the request may
    have been sent raises SideEffectOutcomeUnknown instead."""
    url = os.environ.get(API_URL_ENV, "").strip().rstrip("/")
    secret = os.environ.get("EAP_SECRETS_KEY")
    if not url or not secret:
        return error(UNAVAILABLE, f"workflow management is not configured for this worker ({API_URL_ENV} and EAP_SECRETS_KEY)")
    token = mint_run_token(signing_key(secret), tenant_id, run_id)
    try:
        async with _client_factory(url) as client:
            response = await client.post(
                f"{path_prefix}/{path}", json={"args": args, "tool_call_id": tool_call_id},
                headers={"Authorization": f"Bearer {token}"},
            )
        body = response.json()
    except Exception as exc:  # noqa: BLE001 - reduced to a stable code
        log_failure(log, "workflow management call failed", exc, code=UNAVAILABLE, run_id=run_id, tenant_id=tenant_id)
        if isinstance(exc, _NOT_SENT):
            return error(UNAVAILABLE, "the platform could not be reached; the call was not sent")
        if unknown_key is not None:
            raise SideEffectOutcomeUnknown(unknown_key) from None
        return error(UNAVAILABLE, "the platform did not answer; the call may or may not have run")
    if unknown_key is not None and response.status_code in _NO_ANSWER_STATUSES:
        raise SideEffectOutcomeUnknown(unknown_key)
    if response.status_code == 200 and isinstance(body, dict) and isinstance(body.get("result"), dict):
        return body["result"]
    return _refusal(response.status_code, body)


_STATUS_CODES = {401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict", 422: "invalid", 503: "unavailable"}


def _refusal(status: int, body: Any) -> dict[str, Any]:
    body = body if isinstance(body, dict) else {}
    detail = body.get("detail")
    code = body.get("code")
    if isinstance(detail, dict):
        code = code or detail.get("code")
        detail = detail.get("message") or detail.get("code")
    elif isinstance(detail, list):
        detail = "; ".join(str(item.get("msg", item) if isinstance(item, dict) else item) for item in detail[:6])
    code = str(code) if code and code != "service_error" else _STATUS_CODES.get(status, "error")
    return error(code, str(detail or code)[:600])


async def _allowlist(tenant_id: str) -> Any:
    from eap_worker.architect_allowlist import approved_for_tenant
    from eap_worker.runtime import get_runtime

    return await approved_for_tenant(get_runtime().engine, tenant_id)


async def _compiled(tenant_id: str, args: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """`save_draft`'s arguments with the spec compiled to the platform's format, or the error the model reads."""
    from eap_worker.architect_tools import _code, coerce_spec

    spec, problem = coerce_spec(ArchitectWorkflowSpec, args.get("spec"))
    if problem is not None:
        return None, problem
    try:
        compiled = compile_workflow(spec, await _allowlist(tenant_id))
    except ValueError as exc:
        code, message = _code(exc)
        return None, error(code, message)
    return {**args, "spec": compiled.model_dump(mode="json")}, None


class WorkflowManagementToolset(AbstractToolset[Any]):
    """The `workflows__*` tools. Their definitions are fixed here; a change goes through the side-effect store under
    the run and tool call id, so a crashed and replayed call returns its recorded result."""

    @property
    def id(self) -> str | None:
        return None  # always inside the run's DynamicToolset, which carries the durable id

    @property
    def names(self) -> frozenset[str]:
        return frozenset(WORKFLOW_MANAGEMENT_TOOL_PREFIX + action for action in _TOOLS)

    def owns(self, name: str) -> bool:
        return name in self.names

    def _tool(self, tool_def: ToolDefinition) -> ToolsetTool[Any]:
        return ToolsetTool(toolset=self, tool_def=tool_def, max_retries=1, args_validator=_ANY_ARGS)

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        out: dict[str, ToolsetTool[Any]] = {}
        for action, (model, _writes, description) in _TOOLS.items():
            name = WORKFLOW_MANAGEMENT_TOOL_PREFIX + action
            out[name] = self._tool(ToolDefinition(
                name=name, description=description, parameters_json_schema=model.model_json_schema(),
            ))
        return out

    async def get_tool_for_tool_def(self, tool_def: ToolDefinition, ctx: RunContext[Any]) -> ToolsetTool[Any]:
        if not self.owns(tool_def.name):
            raise KeyError(tool_def.name)
        return self._tool(tool_def)

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]) -> Any:
        action = name.removeprefix(WORKFLOW_MANAGEMENT_TOOL_PREFIX)
        tenant_id, run_id = ctx.deps.tenant_id, str(ctx.deps.run_id)
        _model, writes, _description = _TOOLS[action]
        if action == ASK_ARCHITECT:
            raise RuntimeError("ask_architect is run by ArchitectHandoffCapability, never by the toolset")
        if action == "save_draft":
            compiled, problem = await _compiled(tenant_id, tool_args)
            if problem is not None:
                return problem
            tool_args = compiled
        if not writes:
            return await call_api(tenant_id, run_id, action, tool_args, ctx.tool_call_id)
        if ctx.tool_call_id is None:
            raise ValueError("tool_call_id is required for a workflow change")
        key = agent_call_key(ctx, f"workflows:{run_id}:{ctx.tool_call_id}", "workflows")
        loop = asyncio.get_running_loop()
        call_id = ctx.tool_call_id

        unknown_key = key if action in STARTS_A_RUN else None

        def call() -> dict[str, Any]:
            return asyncio.run_coroutine_threadsafe(
                call_api(tenant_id, run_id, action, tool_args, call_id, unknown_key=unknown_key), loop).result()

        result, _performed = await asyncio.to_thread(run_side_effect, ctx.deps.side_effects, key, call)
        return result


def management_toolset_for_run(spec: Any) -> WorkflowManagementToolset | None:
    """The tools for a run whose spec has the capability, else None (every other run's toolset is unchanged)."""
    return WorkflowManagementToolset() if WORKFLOW_MANAGEMENT_TOOL_ID in spec.tools else None


# ------------------------------------------------------------------------------------------- the gate


def gated_action(spec: Any, tool_name: str) -> str | None:
    """The management action of a call that may need approval, for a spec with the capability; else None."""
    from eap_schemas.supervision import WORKFLOW_MANAGEMENT_GATED_ACTIONS

    if WORKFLOW_MANAGEMENT_TOOL_ID not in getattr(spec, "tools", ()):
        return None
    action = tool_name.removeprefix(WORKFLOW_MANAGEMENT_TOOL_PREFIX)
    return action if action != tool_name and action in WORKFLOW_MANAGEMENT_GATED_ACTIONS else None


@DBOS.step(name="eap.workflow_assess")
async def assess_step(tenant_id: str, run_id: str, action: str, args: dict[str, Any], tool_call_id: str) -> bool:
    """Whether the API wants a person to approve this call (recorded, so a replay takes the same path). An error answers
    False: the call then runs and the API refuses it itself."""
    answer = await call_api(tenant_id, run_id, f"{action}/assess", args, tool_call_id)
    return answer.get("needs_approval") is True


# ------------------------------------------------------------------------------------------- the hand-off
# `workflows__ask_architect` runs workflow-side, like an agent tool: the API decides and briefs (a recorded step), the
# tenant's Architect runs as the call's child run (eap_worker.agent_tools.call_agent) with read tools, a save of that
# one workflow and of agent drafts within the API's `agent_scope`, and the API says what changed (a recorded step).


def architect_child_spec(spec_json: str) -> str:
    """The Architect's spec for a hand-off: its read tools, `save_workflow` and `save_agent` (drafts). Nothing that
    publishes, and no control plane (`platform.list_capabilities` brings it). Pure."""
    spec = json.loads(spec_json)
    spec["tools"] = [t for t in spec.get("tools") or [] if t in ARCHITECT_HANDOFF_TOOL_IDS]
    for section in ("approvals", "mcp_tools", "agent_tools", "workflow_tools"):
        spec.pop(section, None)
    return json.dumps(spec)


@DBOS.step(name="eap.workflow_handoff")
async def handoff_brief_step(tenant_id: str, run_id: str, args: dict[str, Any], tool_call_id: str) -> dict[str, Any]:
    return await call_api(tenant_id, run_id, ASK_ARCHITECT, args, tool_call_id)


@DBOS.step(name="eap.workflow_handoff_report")
async def handoff_report_step(
    tenant_id: str, run_id: str, workflow_id: str, baseline: dict[str, Any], tool_call_id: str
) -> dict[str, Any]:
    args = {"workflow_id": workflow_id, **baseline}
    return await call_api(tenant_id, run_id, "architect_report", args, tool_call_id)


async def hand_to_architect(ctx: RunContext[Any], call_id: str, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """One `workflows__ask_architect` call: the refusal, or what the Architect changed."""
    from eap_worker.agent_tools import call_agent

    tenant_id, run_id = ctx.deps.tenant_id, str(ctx.deps.run_id)
    found = await handoff_brief_step(tenant_id, run_id, args, call_id)
    if found.get("status") != "brief":
        return found
    ref = AgentToolRef(
        agent_id=found["architect"]["agent_id"], version=found["architect"]["version"],
        timeout_seconds=HANDOFF_TIMEOUT_S, max_calls_per_run=HANDOFF_MAX_CALLS,
    )
    failed: str | None = None
    answer: dict[str, Any] = {}
    try:
        answer = await call_agent(
            ctx, call_id, tool_name, ref, found["brief"], child_spec=architect_child_spec,
            started_data={HANDOFF_EVENT_FIELD: found["workflow_slug"],
                          HANDOFF_AGENTS_FIELD: found.get("agent_scope")},
        )
    except ToolFailed as exc:
        failed = str(exc.message)
    report = await handoff_report_step(tenant_id, run_id, found["workflow_id"], found["baseline"], call_id)
    if "error" in report:
        return report
    child = answer.get("run_id") or agent_tool_child_run_id(run_id, call_id)
    if failed is not None:  # it may have saved before it failed: the report says
        return {**report, **error("architect_failed", failed[:600]), "architect_run_id": child}
    return {
        **report, "status": "drafted" if report.get("changed") or report.get("agents") else "unchanged",
        "architect_run_id": child,
        "architect_said": answer.get("output"),
    }


async def handoff_of(rt: Any, tenant_id: str, run_id: str) -> dict[str, Any] | None:
    """What a hand-off's Architect run may save, `{workflow (slug), create, edit}`; None for every other run."""

    def read() -> dict[str, Any] | None:
        run = rt.run_store.get_run(tenant_id, uuid.UUID(run_id)) or {}
        parent, call_id = run.get("parent_run_id"), run.get("parent_step_id")
        if parent is None or call_id is None:
            return None
        started = rt.event_log.get_event(tenant_id, str(parent), f"agent_tool:{call_id}:started")
        if started is None or started.data.get(HANDOFF_EVENT_FIELD) is None:
            return None
        agents = started.data.get(HANDOFF_AGENTS_FIELD) or {}
        return {"workflow": started.data[HANDOFF_EVENT_FIELD], "create": bool(agents.get("create")),
                "edit": list(agents.get("edit") or ())}

    return await asyncio.to_thread(read)


class ArchitectHandoffCapability(AbstractCapability[Any]):
    """Runs `workflows__ask_architect` workflow-side; every other tool passes through."""

    async def wrap_tool_execute(
        self, ctx: RunContext[Any], *, call: ToolCallPart, tool_def: ToolDefinition, args: Any, handler: Any
    ) -> Any:
        spec = getattr(ctx.deps, "spec", None)
        if (tool_def.name != WORKFLOW_MANAGEMENT_TOOL_PREFIX + ASK_ARCHITECT
                or WORKFLOW_MANAGEMENT_TOOL_ID not in getattr(spec, "tools", ())):
            return await handler(args)
        return await hand_to_architect(ctx, call.tool_call_id, call.tool_name, args)

    @classmethod
    def get_serialization_name(cls) -> str | None:
        return None


# ------------------------------------------------------------------------------------------- the tool


async def workflows_manage(ctx: RunContext[RunDeps]) -> dict[str, Any]:
    """Describe workflow management: what a workflow may use (offer only these), the step kinds and how to write them,
    and when this agent needs a person's approval. Call it before writing a workflow. The `workflows__*` tools do the
    work: list, get, runs and run_detail (why a run failed), ask_architect, save_draft, validate, publish, run_now and
    the schedule_* tools. When a run failed, read its classification first: report model_provider, external_service and
    platform failures plainly and change nothing; hand a workflow_definition problem to ask_architect."""
    from eap_worker.architect_tools import list_workflow_step_kinds

    spec = getattr(ctx.deps, "spec", None)
    settings = effective_supervision(spec) if spec is not None else effective_supervision({})
    return {
        "approved": (await _allowlist(ctx.deps.tenant_id)).model_dump(mode="json"),
        "step_kinds": await list_workflow_step_kinds(),
        "policy": {
            "change_approval": settings.change_approval,
            "always_asks": "a change that widens what runs can use (a new secret, host, tool, agent or workflow) always "
                           "needs a person, as does activating or publishing under every_change",
        },
    }


def register_workflow_management_tools(registry: Any) -> None:
    from eap_schemas.tools import TOOL_DECLARATIONS

    registry.register(TOOL_DECLARATIONS[WORKFLOW_MANAGEMENT_TOOL_ID], workflows_manage)


__all__ = [
    "ArchitectHandoffCapability", "WorkflowManagementToolset", "architect_child_spec", "assess_step", "call_api",
    "gated_action", "handoff_of", "management_toolset_for_run", "register_workflow_management_tools",
]
