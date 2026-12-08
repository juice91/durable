"""Tenant API keys for third-party AG-UI frontends (AG-UI milestone, AGUI.3; D16).

- POST   /api-keys            create a key: 201 with the plaintext `key` (`pos_<id>_<secret>`), the
                              only time it is ever returned (`Cache-Control: no-store`);
- GET    /api-keys            the tenant's keys, revoked and expired ones included, newest first,
                              never a secret or hash;
- DELETE /api-keys/{key_id}   revoke (204, idempotent); another tenant's or an unknown key is 404.

These management routes take a person (`current_principal`: any user identity provider, the dev bearer
in dev mode included), and the policy engine decides what they may do (`services/api_keys.py`: an admin
creates, lists and revokes): an API key gets 401. A key
is accepted only by `eap_api.auth.agui_principal`, on `/api/v1/ag-ui/*`. Nothing here logs a key.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from eap_api.auth import Principal, current_principal
from eap_api.request_guard import guarded_json_route
from eap_api.schemas import ErrorDetail
from eap_api.service_deps.connections import ApiKeyServiceDep
from eap_api.services.api_keys import (
    API_KEY_ALLOWLIST_ID_MAX_CHARS,
    API_KEY_ALLOWLIST_MAX_ITEMS,
    API_KEY_NAME_MAX_CHARS,
    API_KEY_NOT_FOUND_DETAIL,  # noqa: F401
    API_KEY_ORIGIN_MAX_CHARS,
    API_KEY_ORIGINS_MAX_ITEMS,
    ApiKeyRecord,
)

MAX_API_KEY_BODY_BYTES = 64 * 1024
MAX_API_KEY_BODY_DEPTH = 8

ApiKeyRoute = guarded_json_route(max_body_bytes=MAX_API_KEY_BODY_BYTES, max_depth=MAX_API_KEY_BODY_DEPTH)

router = APIRouter(
    tags=["api-keys"], responses={401: {"model": ErrorDetail}, 404: {"model": ErrorDetail}}, route_class=ApiKeyRoute
)

PrincipalDep = Annotated[Principal, Depends(current_principal)]

IdItem = Annotated[str, Field(min_length=1, max_length=API_KEY_ALLOWLIST_ID_MAX_CHARS)]
OriginItem = Annotated[str, Field(min_length=1, max_length=API_KEY_ORIGIN_MAX_CHARS)]


class ApiKeyCreate(BaseModel):
    """Body of POST /api-keys.

    Leaving out `agent_ids`, `workflow_ids` and `memory_store_ids` makes a tenant-wide key (every agent,
    workflow and memory store). Giving any restricts the key on all three: the others are stored as []
    (nothing), so an agent-only key runs no workflow and reads no memory store. A null (or absent)
    `allowed_origins` means any origin."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=API_KEY_NAME_MAX_CHARS)
    scopes: list[Literal["agui:run", "mcp", "manage", "otlp", "publish", "approvals:own"]] = Field(default_factory=lambda: ["agui:run"], min_length=1, max_length=8)
    agent_ids: list[IdItem] | None = Field(default=None, max_length=API_KEY_ALLOWLIST_MAX_ITEMS)
    workflow_ids: list[IdItem] | None = Field(default=None, max_length=API_KEY_ALLOWLIST_MAX_ITEMS)
    memory_store_ids: list[IdItem] | None = Field(default=None, max_length=API_KEY_ALLOWLIST_MAX_ITEMS)
    allowed_origins: list[OriginItem] | None = Field(default=None, max_length=API_KEY_ORIGINS_MAX_ITEMS)
    expires_at: datetime | None = None


class ApiKeyOut(BaseModel):
    """A key as listed: the non-secret `prefix` (`pos_<id>_`) identifies it; no secret, no hash."""

    id: str
    name: str
    prefix: str
    status: Literal["active", "revoked", "expired"]
    scopes: list[str]
    agent_ids: list[str] | None
    workflow_ids: list[str] | None
    memory_store_ids: list[str] | None = None
    allowed_origins: list[str] | None
    created_by: str
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None
    # A personal key names its owner (subject and the e-mail at creation); both null for a tenant key.
    owner_subject: str | None = None
    owner_email: str | None = None
    # A key that backs an MCP OAuth connection (a chat product's sign-in) is not one a person made: it names the
    # connection (grant id) and says how many active connections revoking it cuts (0 or 1: a grant has its own key).
    oauth_grant_id: str | None = None
    oauth_active_grants: int = 0


class ApiKeyCreated(ApiKeyOut):
    """POST /api-keys: the key plus its plaintext, `key`, shown this once."""

    key: str


class ApiKeyList(BaseModel):
    items: list[ApiKeyOut]


def _out(record: ApiKeyRecord) -> dict:
    return dict(
        id=record.id,
        name=record.name,
        prefix=record.prefix,
        status=record.status(),
        scopes=list(record.scopes),
        agent_ids=None if record.agent_ids is None else list(record.agent_ids),
        workflow_ids=None if record.workflow_ids is None else list(record.workflow_ids),
        allowed_origins=None if record.allowed_origins is None else list(record.allowed_origins),
        memory_store_ids=None if record.memory_store_ids is None else list(record.memory_store_ids),
        created_by=record.created_by,
        created_at=record.created_at,
        expires_at=record.expires_at,
        revoked_at=record.revoked_at,
        last_used_at=record.last_used_at,
        owner_subject=record.owner_subject,
        owner_email=record.owner_email,
        oauth_grant_id=record.oauth_grant_id,
        # Grant and backing key share their expiry and are revoked together, so the key's status is the grant's.
        oauth_active_grants=1 if record.oauth_grant_id and record.status() == "active" else 0,
    )


@router.post(
    "/api-keys",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiKeyCreated,
    responses={409: {"model": ErrorDetail}, 422: {"model": ErrorDetail}},
)
async def create_api_key(body: ApiKeyCreate, principal: PrincipalDep, service: ApiKeyServiceDep) -> JSONResponse:
    """Create a key. 422 for an unknown agent, workflow or memory store id of this tenant, a bad origin or a past
    `expires_at`; 409 past the tenant's active-key cap. The response is the only place the
    plaintext key ever appears."""
    created = await run_in_threadpool(
        lambda: service.create(
            principal.tenant_id,
            principal.user_id,
            name=body.name,
            scopes=body.scopes,
            agent_ids=body.agent_ids,
            workflow_ids=body.workflow_ids,
            allowed_origins=body.allowed_origins,
            expires_at=body.expires_at,
            memory_store_ids=body.memory_store_ids,
        )
    )
    payload = ApiKeyCreated(**_out(created.record), key=created.key)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content=payload.model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api-keys", response_model=ApiKeyList)
async def list_api_keys(principal: PrincipalDep, service: ApiKeyServiceDep) -> ApiKeyList:
    records = await run_in_threadpool(service.list, principal.tenant_id)
    return ApiKeyList(items=[ApiKeyOut(**_out(r)) for r in records])


@router.delete("/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def revoke_api_key(
    principal: PrincipalDep,
    service: ApiKeyServiceDep,
    key_id: Annotated[str, Path(max_length=64)],
) -> Response:
    """Revoke a key (idempotent). The key stops working at once (every request re-reads it)."""
    await run_in_threadpool(service.revoke, principal.tenant_id, key_id, principal.user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
