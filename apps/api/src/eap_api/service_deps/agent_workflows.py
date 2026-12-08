"""Provider of the agent workflow management service, and the run-token identity of its route."""

from __future__ import annotations

from typing import Annotated

from eap_iam import ACTION_AGENT_WORKFLOWS, Principal
from fastapi import Depends, Request

from eap_api.auth import authenticate_request
from eap_api.deps import (
    AuditStoreDep,
    EngineDep,
    RunLauncherDep,
    ScheduleStoreDep,
    SessionDep,
    StoresDep,
)
from eap_api.service_deps.connections import PolicyDep, RuntimeDep
from eap_api.service_deps.iam import AuthzServiceDep
from eap_api.service_deps.workflows import build_mcp_publish_listing
from eap_api.services.agent_workflows import AgentWorkflowService
from eap_run_store import AgentSupervisionStore

RUN_KINDS = frozenset({"run"})


async def agent_run_principal(request: Request) -> Principal:
    """A live run of an agent with the workflow management capability (its run token); nothing else is accepted."""
    return await authenticate_request(request, RUN_KINDS, ACTION_AGENT_WORKFLOWS)


AgentRunDep = Annotated[Principal, Depends(agent_run_principal)]


def get_agent_workflow_service(
    session: SessionDep, engine: EngineDep, authz: AuthzServiceDep, stores: StoresDep, launcher: RunLauncherDep,
    schedules: ScheduleStoreDep, audit: AuditStoreDep, policy: PolicyDep, runtime: RuntimeDep,
) -> AgentWorkflowService:
    run_store, event_log = stores
    return AgentWorkflowService(
        session, authz, run_store, event_log, launcher, schedules, AgentSupervisionStore(engine), audit,
        build_mcp_publish_listing(engine, policy, runtime))


AgentWorkflowServiceDep = Annotated[AgentWorkflowService, Depends(get_agent_workflow_service)]
