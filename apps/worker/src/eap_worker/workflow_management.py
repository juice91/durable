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
import logging
import os
from collections.abc import Callable
from typing import Any

import httpx2
from dbos import DBOS
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema

from eap_observability import log_failure
from eap_run_store.run_tokens import mint_run_token, signing_key
from eap_runtime import RunDeps, run_side_effect
from eap_worker.guarded_call import agent_call_key
from eap_schemas.architect import ArchitectWorkflowSpec, compile_workflow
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
    "save_draft": (_SaveDraft, True, "Create a workflow draft, or replace the draft of workflow_id. A draft is not live."),
    "validate": (_Workflow, False, "Check the draft as a publish would, publishing nothing: errors, warnings, and whether "
                                   "publishing would need approval and why."),
    "publish": (_Workflow, True, "Publish the draft as the next version, live for every run." + _APPROVAL),
    "run_now": (_RunNow, True, "Start one run of the latest published version now." + _APPROVAL),
    "schedule_list": (_ScheduleList, False, "Schedules (of one workflow when workflow_id is given)."),
    "schedule_create": (_ScheduleCreate, True, "Create an active schedule: the workflow then runs by itself." + _APPROVAL),
    "schedule_pause": (_Schedule, True, "Pause a schedule."),
    "schedule_resume": (_Schedule, True, "Resume a paused schedule." + _APPROVAL),
    "schedule_delete": (_Schedule, True, "Delete a schedule."),
}


# ------------------------------------------------------------------------------------------- the client


def _default_client(base_url: str) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(base_url=base_url, timeout=CALL_TIMEOUT_S, trust_env=False)


# `(base url) -> an async HTTP client`; replaced in tests.
_client_factory: Callable[[str], Any] = _default_client


async def call_api(
    tenant_id: str, run_id: str, path: str, args: dict[str, Any], tool_call_id: str | None = None
) -> dict[str, Any]:
    """One management call as the run: the API's result, or `{"error": {code, message}}` (a refusal keeps its code)."""
    url = os.environ.get(API_URL_ENV, "").strip().rstrip("/")
    secret = os.environ.get("EAP_SECRETS_KEY")
    if not url or not secret:
        return error(UNAVAILABLE, f"workflow management is not configured for this worker ({API_URL_ENV} and EAP_SECRETS_KEY)")
    token = mint_run_token(signing_key(secret), tenant_id, run_id)
    try:
        async with _client_factory(url) as client:
            response = await client.post(
                f"{API_PATH}/{path}", json={"args": args, "tool_call_id": tool_call_id},
                headers={"Authorization": f"Bearer {token}"},
            )
        body = response.json()
    except Exception as exc:  # noqa: BLE001 - reduced to a stable code
        log_failure(log, "workflow management call failed", exc, code=UNAVAILABLE, run_id=run_id, tenant_id=tenant_id)
        return error(UNAVAILABLE, "the platform did not answer; the call may or may not have run")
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

        def call() -> dict[str, Any]:
            return asyncio.run_coroutine_threadsafe(
                call_api(tenant_id, run_id, action, tool_args, call_id), loop).result()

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


# ------------------------------------------------------------------------------------------- the tool


async def workflows_manage(ctx: RunContext[RunDeps]) -> dict[str, Any]:
    """Describe workflow management: what a workflow may use (offer only these), the step kinds and how to write them,
    and when this agent needs a person's approval. Call it before writing a workflow. The `workflows__*` tools do the
    work: list, get, save_draft, validate, publish, run_now and the schedule_* tools."""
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
    "WorkflowManagementToolset", "assess_step", "call_api", "gated_action", "management_toolset_for_run",
    "register_workflow_management_tools",
]
