"""Provider of the approvals service."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from eap_api.deps import ApprovalStoreDep, RunLauncherDep, SessionDep, StoresDep
from eap_api.service_deps.iam import AccessDep, AgUiAccessDep
from eap_api.services.approvals import ApprovalService


def get_approval_service(
    store: ApprovalStoreDep, stores: StoresDep, launcher: RunLauncherDep, access: AccessDep, db: SessionDep
) -> ApprovalService:
    run_store, event_log = stores
    return ApprovalService(store, event_log, launcher, access, db, run_store)


ApprovalServiceDep = Annotated[ApprovalService, Depends(get_approval_service)]


def get_agui_approval_service(
    access: AgUiAccessDep, store: ApprovalStoreDep, stores: StoresDep, launcher: RunLauncherDep, db: SessionDep
) -> ApprovalService:
    """The same service for the AG-UI routes, whose caller may be a key or the dev bearer."""
    run_store, event_log = stores
    return ApprovalService(store, event_log, launcher, access, db, run_store)


AgUiApprovalServiceDep = Annotated[ApprovalService, Depends(get_agui_approval_service)]
