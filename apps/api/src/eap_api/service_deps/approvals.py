"""Provider of the approvals service."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from eap_api.deps import (
    ApprovalStoreDep, AuditStoreDep, EngineDep, OptionalBlobStoreDep, RunLauncherDep, SessionDep, StoresDep,
    WebhookStoreDep,
)
from eap_api.service_deps.connections import PolicyDep, RuntimeDep, build_secret_usage_service
from eap_api.service_deps.iam import AccessDep, AgUiAccessDep
from eap_api.service_deps.operations import build_operation_executor
from eap_api.services.approvals import ApprovalService


def get_approval_service(
    store: ApprovalStoreDep, stores: StoresDep, launcher: RunLauncherDep, access: AccessDep, db: SessionDep,
    engine: EngineDep, webhooks: WebhookStoreDep, audit: AuditStoreDep, policy: PolicyDep, runtime: RuntimeDep,
    blobs: OptionalBlobStoreDep,
) -> ApprovalService:
    run_store, event_log = stores
    return ApprovalService(
        store, event_log, launcher, access, db, run_store, build_secret_usage_service(db, engine, webhooks, access),
        executor=build_operation_executor(db, engine, stores, launcher, audit, policy, runtime, blobs))


ApprovalServiceDep = Annotated[ApprovalService, Depends(get_approval_service)]


def get_agui_approval_service(
    access: AgUiAccessDep, store: ApprovalStoreDep, stores: StoresDep, launcher: RunLauncherDep, db: SessionDep,
    engine: EngineDep, webhooks: WebhookStoreDep, audit: AuditStoreDep, policy: PolicyDep, runtime: RuntimeDep,
    blobs: OptionalBlobStoreDep,
) -> ApprovalService:
    """The same service for the AG-UI routes, whose caller may be a key or the dev bearer."""
    run_store, event_log = stores
    return ApprovalService(
        store, event_log, launcher, access, db, run_store, build_secret_usage_service(db, engine, webhooks, access),
        executor=build_operation_executor(db, engine, stores, launcher, audit, policy, runtime, blobs))


AgUiApprovalServiceDep = Annotated[ApprovalService, Depends(get_agui_approval_service)]
