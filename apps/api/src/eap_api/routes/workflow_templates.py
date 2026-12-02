"""The built-in workflow templates (docs/workflows/templates.md).

- GET  /workflow-templates              the templates, what each needs and whether this platform can take it
- GET  /workflow-templates/{id}         one template: its definitions, setup, suggested triggers and eval suite
- POST /workflow-templates/{id}/use     copy it into the tenant as drafts (agents, workflow, eval suite)

Using a template publishes nothing and creates no secret, schedule or webhook trigger.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from eap_api.auth import Principal, current_principal
from eap_api.request_guard import GuardedJsonRoute
from eap_api.service_deps.workflow_templates import WorkflowTemplateServiceDep

router = APIRouter(prefix="/workflow-templates", tags=["workflow templates"], route_class=GuardedJsonRoute)

PrincipalDep = Annotated[Principal, Depends(current_principal)]


class UseTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The model the new agents get ("provider:name"); absent: the platform's default.
    model: str | None = Field(default=None, min_length=3, max_length=200, pattern=r"^[^:\s]+:\S+$")


@router.get("")
def list_templates(principal: PrincipalDep, service: WorkflowTemplateServiceDep) -> JSONResponse:
    """`{items: [{id, wave, title, summary, shows, secrets: [{name, purpose}], tools, available, missing}]}`. `missing`
    holds `tool:<id>` for a tool that is off and `model` when there is no model to give the agents."""
    return JSONResponse(content=service.list(principal.tenant_id))


@router.get("/{template_id}", responses={404: {"description": "template_not_found"}})
def get_template(template_id: str, principal: PrincipalDep, service: WorkflowTemplateServiceDep) -> JSONResponse:
    """The list entry plus `licence, setup, triggers, sample_input, agents, workflow, eval`."""
    return JSONResponse(content=service.get(principal.tenant_id, template_id))


@router.post(
    "/{template_id}/use", status_code=status.HTTP_201_CREATED,
    responses={404: {"description": "template_not_found"}, 409: {"description": "template_unavailable"},
               422: {"description": "model_not_allowed"}},
)
def use_template(
    template_id: str, body: UseTemplateRequest, principal: PrincipalDep, service: WorkflowTemplateServiceDep
) -> JSONResponse:
    """201 `{template_id, workflow_id, slug, name, agents: [{template_id, id, agent_id, name}], eval_suite_id,
    secrets, setup}`: new drafts. Publish the agents, then the workflow."""
    return JSONResponse(
        content=service.use(principal.tenant_id, template_id, body.model),
        status_code=status.HTTP_201_CREATED,
    )
