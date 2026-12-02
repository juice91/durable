"""Provider of the workflow import service."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from sqlalchemy.engine import Engine

from eap_api.deps import EngineDep
from eap_api.ports import RunStarter
from eap_api.service_deps.architect import ArchitectServiceDep, build_architect_service
from eap_api.service_deps.connections import SecretServiceDep
from eap_api.service_deps.iam import AccessDep
from eap_api.services.workflow_import_sessions import ImportSessions
from eap_api.services.workflow_imports import WorkflowImportService
from eap_run_store import WorkflowImportSessionStore, WorkflowImportStore


def build_workflow_import_service(engine: Engine, runs: RunStarter) -> WorkflowImportService:
    """An import service from plain collaborators, without access (the MCP control tools bind theirs). It stores no
    secret and keeps no preview session: only a person does that, in Studio."""
    return WorkflowImportService(build_architect_service(engine, runs), WorkflowImportStore(engine))


def build_import_sessions(engine: Engine) -> ImportSessions:
    return ImportSessions(WorkflowImportSessionStore(engine))


def get_workflow_import_service(
    engine: EngineDep, architect: ArchitectServiceDep, secrets: SecretServiceDep, access: AccessDep
) -> WorkflowImportService:
    return WorkflowImportService(
        architect, WorkflowImportStore(engine), access, secrets=secrets, sessions=build_import_sessions(engine))


WorkflowImportServiceDep = Annotated[WorkflowImportService, Depends(get_workflow_import_service)]
