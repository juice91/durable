"""Provider of the import resolution service (the Architect resolves an import's open items)."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from eap_api.deps import EngineDep, SessionDep
from eap_api.service_deps.architect import build_architect_service
from eap_api.service_deps.iam import AccessDep
from eap_api.service_deps.runs import RunServiceDep
from eap_api.services.import_resolution import ImportResolutionService
from eap_api.services.runs import RunService
from eap_run_store import AuditStore, ImportResolutionStore, RunStore, WorkflowImportStore
from eap_run_store.mcp_catalog import CatalogStore
from eap_run_store.secrets import SecretStore


def build_import_resolution_service(db: Session, engine: Engine, runs: RunService) -> ImportResolutionService:
    """From plain collaborators, without access (the MCP control tools bind theirs)."""
    return ImportResolutionService(
        db, WorkflowImportStore(engine), ImportResolutionStore(engine), build_architect_service(engine, runs), runs,
        RunStore(engine), CatalogStore(engine), SecretStore(engine, None), AuditStore(engine))


def get_import_resolution_service(
    db: SessionDep, engine: EngineDep, runs: RunServiceDep, access: AccessDep
) -> ImportResolutionService:
    return build_import_resolution_service(db, engine, runs).bind_access(access)


ImportResolutionServiceDep = Annotated[ImportResolutionService, Depends(get_import_resolution_service)]
