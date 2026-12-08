"""Providers of the workflow services."""

from __future__ import annotations

from typing import Annotated

from eap_mcp_runtime import McpRuntime
from eap_secrets.outbound import OutboundPolicy
from fastapi import Depends
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from eap_api.deps import EngineDep, SessionDep
from eap_api.service_deps.connections import PolicyDep, RuntimeDep, build_mcp_connection_service
from eap_api.service_deps.iam import AccessDep
from eap_api.services.access import Access
from eap_api.services.mcp_publish import McpPublishListing
from eap_api.services.workflows import WorkflowService


def build_mcp_publish_listing(engine: Engine, policy: OutboundPolicy, runtime: McpRuntime) -> McpPublishListing:
    """The live tool listing a publish of `mcp_tool` steps needs. The platform's own read, like the Architect's tool
    discovery: its connection service carries no Access (who may publish is checked by the service that publishes)."""
    return McpPublishListing(engine, build_mcp_connection_service(engine, policy, runtime))


def build_workflow_service(
    session: Session, engine: Engine, policy: OutboundPolicy, runtime: McpRuntime, access: Access | None = None
) -> WorkflowService:
    return WorkflowService(session, access, build_mcp_publish_listing(engine, policy, runtime))


def get_workflow_service(
    session: SessionDep, engine: EngineDep, policy: PolicyDep, runtime: RuntimeDep, access: AccessDep
) -> WorkflowService:
    return build_workflow_service(session, engine, policy, runtime, access)


WorkflowServiceDep = Annotated[WorkflowService, Depends(get_workflow_service)]
