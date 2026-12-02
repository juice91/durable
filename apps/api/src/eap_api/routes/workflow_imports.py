"""Importing a workflow file (docs/workflows/import.md).

- POST /workflow-imports/preview   convert an n8n or Dify file: the drafts, the report and what to confirm
- POST /workflow-imports           create the drafts (attest: true), store the chosen secrets, record the import
- GET  /workflow-imports           past imports
- GET  /workflow-imports/{id}      one import with its report
- POST /workflows/{id}/import-resolution   ask the Architect to resolve the open items of an imported workflow
- GET  /workflows/{id}/import-resolution   what is open, and the latest answer per item
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import JSONResponse

from eap_api.auth import Principal, current_principal
from eap_api.request_guard import guarded_json_route
from eap_api.service_deps.import_resolution import ImportResolutionServiceDep
from eap_api.service_deps.workflow_imports import WorkflowImportServiceDep
from eap_api.workflows.import_schemas import CreateImportRequest, PreviewImportRequest, ResolveImportRequest

# A file of 2 MiB (the converter's own cap) as a JSON string, escaped.
MAX_BODY_BYTES = 5 * 1024 * 1024

router = APIRouter(
    prefix="/workflow-imports", tags=["workflow imports"],
    route_class=guarded_json_route(max_body_bytes=MAX_BODY_BYTES),
)

resolution_router = APIRouter(
    prefix="/workflows", tags=["workflow imports"], route_class=guarded_json_route(max_body_bytes=1024))

PrincipalDep = Annotated[Principal, Depends(current_principal)]
REFUSED = {403: {"description": "forbidden, not_a_person"}, 409: {"description": "secret_name_taken"},
           422: {"description": "The file's refusal code, e.g. parse_failed, too_large, unknown_format, or a choice's: "
                 "import_session_expired, secret_name_invalid, unknown_secret_item"},
           429: {"description": "import_busy"}}


@router.post("/preview", responses=REFUSED)
def preview_import(
    body: PreviewImportRequest, principal: PrincipalDep, service: WorkflowImportServiceDep
) -> JSONResponse:
    """`{source, workflows, agents, suggested, report, secrets, emails, can_store_secrets, session_id,
    session_expires_at}`: what an import would create. Creates no definition and no secret. `secrets` are the literal
    secrets found (never their values, which a short-lived sealed session keeps); `emails` the addresses that become
    inputs."""
    return JSONResponse(content=service.preview(principal.tenant_id, body.content, body.format, body.file_name))


@router.post("", status_code=status.HTTP_201_CREATED, responses=REFUSED)
def create_import(
    body: CreateImportRequest, principal: PrincipalDep, service: WorkflowImportServiceDep
) -> JSONResponse:
    """201 `{id, source, workflows: [{workflow_id, slug, name}], agents: [{agent_id, slug, name, source_id}],
    suggested, report, secrets: {stored, reused}}`: new drafts, and the secrets the person chose to store. Nothing is
    published, scheduled or triggered."""
    created = service.create(
        principal.tenant_id, principal.user_id, body.content, body.format, body.file_name, body.source,
        session_id=body.session_id, secrets=body.secrets, email_defaults=body.email_defaults)
    return JSONResponse(content=created, status_code=status.HTTP_201_CREATED)


@router.get("")
def list_imports(
    principal: PrincipalDep, service: WorkflowImportServiceDep, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> JSONResponse:
    """`{items: [{id, format, sha256, file_name, source_url, attested_by, workflow_ids, agent_ids, created_at}]}`."""
    return JSONResponse(content=service.list(principal.tenant_id, limit))


@router.get("/{import_id}", responses={404: {"description": "import_not_found"}})
def get_import(import_id: str, principal: PrincipalDep, service: WorkflowImportServiceDep) -> JSONResponse:
    """The list entry plus `report`."""
    return JSONResponse(content=service.get(principal.tenant_id, import_id))


@resolution_router.post(
    "/{workflow_id}/import-resolution", status_code=status.HTTP_202_ACCEPTED,
    responses={403: {"description": "forbidden, not_a_person_or_manage_key"},
               404: {"description": "not_imported"},
               409: {"description": "nothing_open, resolution_running, architect_unavailable, "
                     "architect_model_not_gateway, archived, no_draft"}})
def ask_architect(
    workflow_id: str, body: ResolveImportRequest, principal: PrincipalDep, service: ImportResolutionServiceDep
) -> JSONResponse:
    """202 as the GET answers, with the resolution running: the Architect drafts, a person publishes. People and keys
    with the `manage` scope only."""
    started = service.start(principal.tenant_id, workflow_id, complete=body.complete)
    return JSONResponse(content=started, status_code=status.HTTP_202_ACCEPTED)


@resolution_router.get("/{workflow_id}/import-resolution", responses={404: {"description": "not_imported"}})
def import_resolution(
    workflow_id: str, principal: PrincipalDep, service: ImportResolutionServiceDep
) -> JSONResponse:
    """`{workflow_id, import_id, open_items, original, draft, resolution: null | {id, run_id, run_status, status,
    complete, items: [{id, kind, outcome, summary, change, route, gap, proposal, note, ...}], widens, changed,
    error}}`."""
    return JSONResponse(content=service.get(principal.tenant_id, workflow_id))
