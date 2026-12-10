"""Provider of the operation service (operation cards), and the services an operation's entry reaches."""

from __future__ import annotations

from typing import Annotated

from eap_blob_store import BlobStore
from eap_run_store import AgentSupervisionStore, OperationProposalStore, WebhookStore
from eap_run_store.chat_attachments import ChatAttachmentStore
from eap_run_store.knowledge import KnowledgeStore
from eap_iam import ACTION_AGENT_OPERATIONS, Principal
from fastapi import Depends, Request
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from eap_api.deps import AuditStoreDep, EngineDep, OptionalBlobStoreDep, RunLauncherDep, SessionDep, StoresDep
from eap_api.ports import RunLauncher
from eap_api.auth import authenticate_request
from eap_api.service_deps.agent_workflows import RUN_KINDS
from eap_api.service_deps.architect import build_architect_service
from eap_api.service_deps.connections import (
    PolicyDep, RuntimeDep, build_mcp_connection_service, build_mcp_server_service, build_secret_service,
    build_secret_usage_service,
)
from eap_api.inbound_guard import webhook_base_url
from eap_api.service_deps.iam import AuthzServiceDep
from eap_api.service_deps.runs import build_run_service
from eap_api.service_deps.workflows import build_workflow_service
from eap_api.services.access import Access
from eap_api.services.agent_grants import AgentGrantService
from eap_api.services.agents import AgentService
from eap_api.services.knowledge import KnowledgeService
from eap_api.services.operations.files import ChatAttachmentBytes
from eap_api.services.operations.executor import OperationExecutor
from eap_api.services.operations.registry import Services
from eap_api.services.operations.service import OperationService
from eap_api.services.run_cancel import RunCancelService
from eap_api.services.secrets import sealed_secret_store
from eap_api.services.webhook_triggers import WebhookTriggerService
from eap_run_store import AuditStore, EventLog, RunStore


async def operation_run_principal(request: Request) -> Principal:
    """A live run of an agent with the `operations.propose` capability (its run token); nothing else is accepted."""
    return await authenticate_request(request, RUN_KINDS, ACTION_AGENT_OPERATIONS)


OperationRunDep = Annotated[Principal, Depends(operation_run_principal)]


def build_operation_services(
    session: Session, engine: Engine, stores: tuple[RunStore, EventLog], launcher: RunLauncher, audit: AuditStore,
    policy, runtime, blobs: BlobStore | None = None,
):
    """A factory of the services an entry reaches, each built with the `Access` it is given."""
    run_store, event_log = stores

    def build(access: Access) -> Services:
        def architect(a: Access):
            mcp = build_mcp_connection_service(engine, policy, runtime, run_store, event_log)
            return build_architect_service(engine, build_run_service(session, run_store, event_log, launcher), mcp, None, a)

        return Services(access, {
            "agents": lambda a: AgentService(session, a),
            "workflows": lambda a: build_workflow_service(session, engine, policy, runtime, a),
            "architect": architect,
            "run_cancel": lambda a: RunCancelService(session, run_store, event_log, launcher, a),
            "grants": lambda a: AgentGrantService(session, a, audit),
            "webhook_triggers": lambda a: WebhookTriggerService(
                WebhookStore(engine), session, engine, sealed_secret_store, webhook_base_url(), a),
            "knowledge": lambda a: KnowledgeService(KnowledgeStore(engine), run_store, launcher, a, blobs),
            "files": lambda a: ChatAttachmentBytes(ChatAttachmentStore(engine), blobs),
            "mcp_servers": lambda a: build_mcp_server_service(session, engine, policy, runtime, a),
            "secrets": lambda a: build_secret_service(session, engine, runtime, WebhookStore(engine), a),
            "secret_usages": lambda a: build_secret_usage_service(session, engine, WebhookStore(engine), a),
        })

    return build


def build_operation_executor(
    session: Session, engine: Engine, stores: tuple[RunStore, EventLog], launcher: RunLauncher, audit: AuditStore,
    policy, runtime, blobs: BlobStore | None = None,
) -> OperationExecutor:
    """What the approval service approves an operation card with, and carries it out."""
    return OperationExecutor(
        OperationProposalStore(engine),
        build_operation_services(session, engine, stores, launcher, audit, policy, runtime, blobs), audit,
    )


def get_operation_service(
    session: SessionDep, engine: EngineDep, authz: AuthzServiceDep, stores: StoresDep, launcher: RunLauncherDep,
    audit: AuditStoreDep, policy: PolicyDep, runtime: RuntimeDep, blobs: OptionalBlobStoreDep,
) -> OperationService:
    return OperationService(
        session, authz, AgentSupervisionStore(engine), OperationProposalStore(engine), audit,
        build_operation_services(session, engine, stores, launcher, audit, policy, runtime, blobs),
    )


OperationServiceDep = Annotated[OperationService, Depends(get_operation_service)]
