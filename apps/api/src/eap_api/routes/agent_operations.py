"""Operation cards proposed by an agent (docs/agents/supervision.md, "Operations as cards").

- POST /agent-operations/find     the operations this run may propose, with their argument schemas
- POST /agent-operations/assess   write and store the card of one proposal (or answer why there is none)
- POST /agent-operations/result   the minimal result of a proposal after a person decided

All three take a live agent run's token only (`eap_run_store.run_tokens`): not a person, not an API key. The worker calls
them for the `operations__*` tools of an agent with the `operations.propose` capability. Nothing here changes anything:
a change is made in the approver's own request.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from eap_api.request_guard import guarded_json_route
from eap_api.schemas import ErrorDetail
from eap_api.service_deps.operations import OperationRunDep, OperationServiceDep

# `check_storable=False`: that guard authenticates a person first. The size, encoding and depth caps stay; the service
# refuses strings Postgres cannot store.
router = APIRouter(
    prefix="/agent-operations", tags=["agent operations"], route_class=guarded_json_route(check_storable=False),
    responses={code: {"model": ErrorDetail} for code in (401, 403, 404, 409, 422)},
)


class AgentOperationCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    args: dict[str, Any] = Field(default_factory=dict)
    tool_call_id: str | None = Field(default=None, min_length=1, max_length=256)


@router.post("/find")
def find(body: AgentOperationCall, principal: OperationRunDep, service: OperationServiceDep) -> dict[str, Any]:
    return {"result": service.find(principal, principal.extra["run_id"], body.args)}


@router.post("/assess")
def assess(body: AgentOperationCall, principal: OperationRunDep, service: OperationServiceDep) -> dict[str, Any]:
    return {"result": service.assess(principal, principal.extra["run_id"], body.args, body.tool_call_id)}


@router.post("/result")
def result(body: AgentOperationCall, principal: OperationRunDep, service: OperationServiceDep) -> dict[str, Any]:
    return {"result": service.result(principal, principal.extra["run_id"], body.tool_call_id)}
