"""Workflow management by an agent (docs/agents/supervision.md).

- POST /agent-workflows/{action}          run one action as the run's principal
- POST /agent-workflows/{action}/assess   whether that call needs a person's approval

Both take a live agent run's token only (`eap_run_store.run_tokens`): not a person, not an API key. The worker calls them
for the `workflows__*` tools of an agent with the `workflows.manage` capability.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from eap_api.request_guard import guarded_json_route
from eap_api.schemas import ErrorDetail
from eap_api.service_deps.agent_workflows import AgentRunDep, AgentWorkflowServiceDep

# `check_storable=False`: that guard authenticates a person first. The size, encoding and depth caps stay; the service
# refuses strings Postgres cannot store.
router = APIRouter(
    prefix="/agent-workflows", tags=["agent workflow management"], route_class=guarded_json_route(check_storable=False),
    responses={code: {"model": ErrorDetail} for code in (401, 403, 404, 409, 422)},
)


class AgentWorkflowCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    args: dict[str, Any] = Field(default_factory=dict)
    tool_call_id: str | None = Field(default=None, min_length=1, max_length=256)


@router.post("/{action}")
def perform(
    action: str, body: AgentWorkflowCall, principal: AgentRunDep, service: AgentWorkflowServiceDep
) -> dict[str, Any]:
    return {"result": service.perform(principal, principal.extra["run_id"], action, body.args, body.tool_call_id)}


@router.post("/{action}/assess")
def assess(
    action: str, body: AgentWorkflowCall, principal: AgentRunDep, service: AgentWorkflowServiceDep
) -> dict[str, Any]:
    return {"result": service.assess(principal, principal.extra["run_id"], action, body.args, body.tool_call_id)}
