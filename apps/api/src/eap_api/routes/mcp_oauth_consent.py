"""The person-only side of MCP OAuth: approving a connection in Studio, a person's own connections, and the platform's
OAuth clients (docs/mcp-control.md, "Connect an OAuth client"). Protocol only.

- POST   /agent-access/oauth/requests/lookup           a code (or, from the browser that started it, the request id) -> what is asked
- POST   /agent-access/oauth/requests/{id}/approve     the ticked scopes -> 201 with the grant id and `redirect_to`
- POST   /agent-access/oauth/requests/{id}/deny        204, or 200 with `redirect_to`
- GET    /agent-access/oauth/grants[?all=true], DELETE .../grants/{id}   the caller's own connections (all=true: every
                                                      connection of the tenant, admins only); revoking is 204 (an admin may end anyone's)
- GET|POST /platform/oauth-clients, PATCH .../{client_id}      the platform's registered clients (a listed operator);
                                                      PATCH edits name, redirect URIs, scopes and enabled;
                                                      DELETE ends every connection of one and removes it (204)

A person signs in to Studio for these (an API key is refused at authentication). They answer 404 `not_enabled` while
`EAP_MCP_OAUTH_ENABLED` is off. The same-browser fact is read from the cookie the authorize page set, never from the body.
Only that browser is given `redirect_to`, the way back to the client; another one gets null (approve) or the 204."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from eap_api.auth import CorePrincipalDep
from eap_api.deps import McpOAuthGuardDep
from eap_api.inbound_guard import client_ip, trusted_proxies_from_env
from eap_api.mcp_oauth_settings import McpOAuthSettings
from eap_api.routes.mcp_oauth_pages import COOKIE_NAME
from eap_api.schemas import ErrorDetail
from eap_api.service_deps.mcp_oauth import McpOAuthServiceDep
from eap_api.services.errors import TooManyRequests

_NO_STORE = {"Cache-Control": "no-store"}


async def _enabled(request: Request, guard: McpOAuthGuardDep, _person: CorePrincipalDep) -> None:
    """After authentication (a caller nobody can identify is 401 whatever the switch says), 404 while OAuth is off, then
    the address limiter."""
    from starlette.concurrency import run_in_threadpool

    if not McpOAuthSettings.from_env().enabled:
        raise HTTPException(status_code=404, detail={"code": "not_enabled", "detail": "OAuth for the MCP endpoint is not enabled"})
    peer = client_ip(request.client.host if request.client else None, request.headers, trusted_proxies_from_env())
    wait = await run_in_threadpool(guard.acquire_ip, peer)
    if wait is not None:
        raise TooManyRequests("too many requests", retry_after=int(wait) + 1, code="rate_limited")


router = APIRouter(
    prefix="/agent-access/oauth", tags=["mcp-oauth"], dependencies=[Depends(_enabled)],
    responses={401: {"model": ErrorDetail}, 403: {"model": ErrorDetail}, 404: {"model": ErrorDetail}},
)
clients_router = APIRouter(
    prefix="/platform/oauth-clients", tags=["mcp-oauth"], dependencies=[Depends(_enabled)],
    responses={401: {"model": ErrorDetail}, 403: {"model": ErrorDetail}, 404: {"model": ErrorDetail}},
)


class LookupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str | None = Field(default=None, max_length=32)
    request_id: str | None = Field(default=None, max_length=64)


class ConsentViewOut(BaseModel):
    request_id: str
    client_name: str
    redirect_host: str
    scopes: list[str]
    resource: str
    same_browser: bool
    expires_at: datetime


class ApproveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scopes: list[str] = Field(min_length=1, max_length=8)


class GrantOut(BaseModel):
    id: str
    client_id: str
    client_name: str | None = None
    # The key that backs the connection: the admin's API keys page lists the connection under it.
    backing_key_id: str
    subject: str
    display_name: str
    scopes: list[str]
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    last_used_at: datetime | None


class GrantList(BaseModel):
    items: list[GrantOut]


@router.post("/requests/lookup", response_model=ConsentViewOut, responses={429: {"model": ErrorDetail}})
async def lookup(
    request: Request, body: LookupBody, principal: CorePrincipalDep, service: McpOAuthServiceDep
) -> ConsentViewOut:
    peer = client_ip(request.client.host if request.client else None, request.headers, trusted_proxies_from_env())
    view = await service.lookup_for_consent(
        body.code, person=principal, address=peer, request_id=body.request_id,
        browser_cookie=request.cookies.get(COOKIE_NAME),
    )
    return ConsentViewOut(**view.__dict__)


@router.post("/requests/{request_id}/approve", status_code=status.HTTP_201_CREATED, responses={409: {"model": ErrorDetail}})
async def approve(
    request: Request, request_id: Annotated[str, Path(max_length=64)], body: ApproveBody, principal: CorePrincipalDep,
    service: McpOAuthServiceDep,
) -> JSONResponse:
    same = await service.browser_matches(request_id, request.cookies.get(COOKIE_NAME))
    done = await service.approve(request_id, person=principal, ticked_scopes=frozenset(body.scopes), same_browser=same)
    return JSONResponse(
        {"grant_id": done.grant.id, "redirect_to": done.redirect_to}, status_code=status.HTTP_201_CREATED,
        headers=_NO_STORE,
    )


@router.post("/requests/{request_id}/deny", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def deny(
    request: Request, request_id: Annotated[str, Path(max_length=64)], principal: CorePrincipalDep,
    service: McpOAuthServiceDep,
) -> Response:
    same = await service.browser_matches(request_id, request.cookies.get(COOKIE_NAME))
    redirect_to = await service.deny(request_id, person=principal, same_browser=same)
    if redirect_to is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return JSONResponse({"redirect_to": redirect_to}, headers=_NO_STORE)


def _grant_out(record, names: dict[str, str]) -> GrantOut:
    return GrantOut(
        id=record.id, client_id=record.client_id, client_name=names.get(record.client_id),
        backing_key_id=record.backing_key_id, subject=record.subject, display_name=record.display_name,
        scopes=sorted(record.scopes - {"mcp"}), created_at=record.created_at, expires_at=record.expires_at,
        revoked_at=record.revoked_at, last_used_at=record.last_used_at,
    )


@router.get("/grants", response_model=GrantList)
async def my_grants(
    principal: CorePrincipalDep, service: McpOAuthServiceDep,
    everyone: Annotated[
        bool, Query(alias="all", description="Every connection of the tenant (a tenant admin's view); 403 for anyone else")
    ] = False,
) -> GrantList:
    """The caller's own connections, newest first; `all=true` is the tenant admin's list of everybody's, the
    revoked and expired ones included."""
    grants = await (service.list_grants(principal) if everyone else service.list_my_grants(principal))
    names = await service.client_names(grants)
    return GrantList(items=[_grant_out(g, names) for g in grants])


@router.delete("/grants/{grant_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def revoke_my_grant(
    grant_id: Annotated[str, Path(max_length=64)], principal: CorePrincipalDep, service: McpOAuthServiceDep
) -> Response:
    await service.revoke_grant(principal, grant_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------------------------------- clients


# One definition of each limit, for registration and for an edit.
ClientName = Annotated[str, Field(min_length=1, max_length=80)]
RedirectUris = Annotated[list[str], Field(min_length=1, max_length=10)]
AllowedScopes = Annotated[list[Literal["mcp", "architect", "manage"]], Field(min_length=1)]


class ClientCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ClientName
    redirect_uris: RedirectUris
    auth_method: Literal["none", "client_secret_post", "client_secret_basic"] = "none"
    allowed_scopes: AllowedScopes = Field(default_factory=lambda: ["architect"])
    loopback_allowed: bool = False


class ClientPatch(BaseModel):
    """The fields to change; one left out (or null) stays. `redirect_uris` is the whole new list."""

    model_config = ConfigDict(extra="forbid")

    name: ClientName | None = None
    redirect_uris: RedirectUris | None = None
    allowed_scopes: AllowedScopes | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def _changes_something(self) -> "ClientPatch":
        if not self.model_dump(exclude_none=True):
            raise ValueError("give at least one field to change")
        return self


class ClientOut(BaseModel):
    id: str
    name: str
    redirect_uris: list[str]
    token_endpoint_auth_method: str
    allowed_scopes: list[str]
    loopback_allowed: bool
    enabled: bool
    created_at: datetime
    # Live connections of the client over every tenant: what disabling or deleting it stops.
    active_connections: int = 0


class ClientCreated(ClientOut):
    client_secret: str | None = None


class ClientList(BaseModel):
    items: list[ClientOut]


def _client_out(record) -> dict:
    return dict(
        id=record.id, name=record.name, redirect_uris=list(record.redirect_uris),
        token_endpoint_auth_method=record.token_endpoint_auth_method, allowed_scopes=sorted(record.allowed_scopes),
        loopback_allowed=record.loopback_allowed, enabled=record.enabled, created_at=record.created_at,
    )


@clients_router.get("", response_model=ClientList)
async def list_clients(principal: CorePrincipalDep, service: McpOAuthServiceDep) -> ClientList:
    clients = await service.list_clients(principal)
    counts = await service.active_connections()
    return ClientList(items=[ClientOut(**_client_out(c), active_connections=counts.get(c.id, 0)) for c in clients])


@clients_router.post("", status_code=status.HTTP_201_CREATED, response_model=ClientCreated, responses={422: {"model": ErrorDetail}})
async def create_client(body: ClientCreate, principal: CorePrincipalDep, service: McpOAuthServiceDep) -> JSONResponse:
    """The client secret of a confidential client is in this answer only."""
    record, secret = await service.create_client(
        principal, name=body.name, redirect_uris=body.redirect_uris, auth_method=body.auth_method,
        allowed_scopes=list(body.allowed_scopes), loopback_allowed=body.loopback_allowed,
    )
    payload = ClientCreated(**_client_out(record), client_secret=secret)
    return JSONResponse(payload.model_dump(mode="json"), status_code=status.HTTP_201_CREATED, headers=_NO_STORE)


@clients_router.patch("/{client_id}", response_model=ClientOut, responses={422: {"model": ErrorDetail}})
async def patch_client(
    client_id: Annotated[str, Path(max_length=64)], body: ClientPatch, principal: CorePrincipalDep,
    service: McpOAuthServiceDep,
) -> ClientOut:
    record = await service.update_client(principal, client_id, **body.model_dump(exclude_none=True))
    counts = await service.active_connections()
    return ClientOut(**_client_out(record), active_connections=counts.get(record.id, 0))


@clients_router.delete("/{client_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def delete_client(
    client_id: Annotated[str, Path(max_length=64)], principal: CorePrincipalDep, service: McpOAuthServiceDep
) -> Response:
    await service.delete_client(principal, client_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
