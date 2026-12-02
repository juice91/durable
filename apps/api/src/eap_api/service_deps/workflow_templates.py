"""Provider of the workflow template service."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from eap_api.service_deps.architect import ArchitectServiceDep
from eap_api.service_deps.evals import EvalServiceDep
from eap_api.service_deps.iam import AccessDep
from eap_api.services.workflow_templates import WorkflowTemplateService


def get_workflow_template_service(
    architect: ArchitectServiceDep, evals: EvalServiceDep, access: AccessDep
) -> WorkflowTemplateService:
    return WorkflowTemplateService(architect, evals, access)


WorkflowTemplateServiceDep = Annotated[WorkflowTemplateService, Depends(get_workflow_template_service)]
