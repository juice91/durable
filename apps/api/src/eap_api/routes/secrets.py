"""Tenant secret routes (secret input, D2; docs/secrets.md). Values are write-only.

- PUT    /secrets/{name}         body {value (1..8192 chars), tags?} -> 200 {restarted: [server_id]}; stores or
                                 replaces the secret (tags left out are kept), then restarts the tenant's managed
                                 MCP servers that refer to it (`secret:<name>` env variables)
- PUT    /secrets/{name}/tags    body {tags: [...]} -> 200 {name, tags}; 422 `secret_tag_invalid`
- GET    /secrets                the tenant's secrets: [{name, tags, created_at, updated_at, used_by:
                                 [{server_id, name}]}], never a value. `?tag=` (repeatable, all must match),
                                 `?usages=true` adds `unused`, `incomplete`, `usages`; `?unused=true` keeps the unused
- GET    /secrets/{name}/usages  {name, unused, incomplete, usages}: what refers to it, as the caller may read it
- GET    /agents/{id}/secrets-used, /workflows/{id}/secrets-used
                                 {secrets}: what the draft and the latest version use
- DELETE /secrets/{name}         204; 404 `secret_not_found`; 409 `secret_in_use` {servers: [{server_id, name}],
                                 triggers, connections: [{connection_id, name}]} while a managed server, a webhook
                                 trigger or a connection refers to it

Dev principals only (`current_principal`; an API key gets 401). The value is encrypted with the
platform key (EAP_SECRETS_KEY; 503 when unset) and never leaves the API process otherwise: it is not
returned, not logged (the access log carries the route template and status only, never a body or
query) and not echoed in a validation error (the body is parsed here, not by FastAPI). An agent
refers to a secret as `secret:<name>`; the worker resolves it at the moment of use."""

from __future__ import annotations

from functools import partial
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Path, Query, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from eap_api.auth import Principal, current_principal
from eap_api.request_guard import guarded_json_route
from eap_api.schemas import ErrorDetail
from eap_api.service_deps.connections import SecretServiceDep, SecretUsageServiceDep
from eap_api.services.secrets import SECRET_IN_USE, SECRET_NAME_INVALID, SECRET_NOT_FOUND, SecretInUse  # noqa: F401

MAX_SECRET_BODY_BYTES = 64 * 1024
MAX_SECRET_BODY_DEPTH = 4

router = APIRouter(
    tags=["secrets"],
    responses={401: {"model": ErrorDetail}, 404: {"model": ErrorDetail}, 409: {"model": ErrorDetail}, 422: {"model": ErrorDetail}, 503: {"model": ErrorDetail}},
    route_class=guarded_json_route(max_body_bytes=MAX_SECRET_BODY_BYTES, max_depth=MAX_SECRET_BODY_DEPTH),
)

PrincipalDep = Annotated[Principal, Depends(current_principal)]
NameParam = Annotated[str, Path(max_length=200)]


@router.put("/secrets/{name}")
async def put_secret(
    name: NameParam, principal: PrincipalDep, service: SecretServiceDep, payload: Annotated[Any, Body()] = None,
) -> Response:
    return JSONResponse(content=await run_in_threadpool(service.put, principal.tenant_id, principal.user_id, name, payload))


@router.put("/secrets/{name}/tags")
async def put_secret_tags(
    name: NameParam, principal: PrincipalDep, service: SecretServiceDep, payload: Annotated[Any, Body()] = None,
) -> Response:
    return JSONResponse(content=await run_in_threadpool(service.set_tags, principal.tenant_id, name, payload))


@router.get("/secrets")
async def list_secrets(
    principal: PrincipalDep, service: SecretServiceDep, tag: Annotated[list[str] | None, Query(max_length=20)] = None,
    usages: bool = False, unused: bool = False,
) -> JSONResponse:
    listed = partial(service.list, principal.tenant_id, tag or [], with_usages=usages, unused_only=unused)
    return JSONResponse(content=await run_in_threadpool(listed))


@router.get("/secrets/{name}/usages")
async def get_secret_usages(name: NameParam, principal: PrincipalDep, service: SecretUsageServiceDep) -> JSONResponse:
    return JSONResponse(content=await run_in_threadpool(service.of_secret, principal.tenant_id, name))


@router.get("/agents/{agent_id}/secrets-used")
async def get_agent_secrets_used(agent_id: UUID, principal: PrincipalDep, service: SecretUsageServiceDep) -> JSONResponse:
    found = await run_in_threadpool(service.of_definition, principal.tenant_id, "agent", str(agent_id))
    return JSONResponse(content=found)


@router.get("/workflows/{workflow_id}/secrets-used")
async def get_workflow_secrets_used(
    workflow_id: UUID, principal: PrincipalDep, service: SecretUsageServiceDep
) -> JSONResponse:
    found = await run_in_threadpool(service.of_definition, principal.tenant_id, "workflow", str(workflow_id))
    return JSONResponse(content=found)


@router.delete("/secrets/{name}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def delete_secret(name: NameParam, principal: PrincipalDep, service: SecretServiceDep) -> Response:
    try:
        await run_in_threadpool(service.delete, principal.tenant_id, name)
    except SecretInUse as exc:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": exc.message, "code": exc.code, "servers": exc.servers, "triggers": exc.triggers,
                "connections": exc.connections,
            },
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
