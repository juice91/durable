"""Connected accounts (docs/design/connected-accounts.md, sections 2 and 8.1). Protocol only.

- GET /apps, /apps/{app}, /app-directory                        anyone who can read the tenant
- POST /apps, PATCH|DELETE /apps/{app}                         an admin, a person
- GET /oauth-clients, PUT /oauth-clients/{provider}            an admin, a person
- GET /me/connections; POST /me/apps/{app}/connect, /me/connect-flows/{flow}, /me/apps/{app}/disconnect,
  /me/apps/{app}/accounts/{id}/default, /me/accounts/{id}/check, /me/accounts/{id}/disconnect;
  GET /me/apps/{app}/disconnect-preview                         a person, their own
- GET|DELETE /iam/members/{member}/connections                 an admin: app, status and dates; may disconnect
- GET /oauth/callback                                          no credential: the provider's redirect

Bodies are parsed by the service, so a refusal never echoes what was sent."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from eap_api.auth import Principal, current_principal
from eap_api.concurrency import IfMatch, etag_responses, read_response, stamp
from eap_api.deps import AccountGuardDep
from eap_api.inbound_guard import client_ip, trusted_proxies_from_env
from eap_api.request_guard import guarded_json_route
from eap_api.service_deps.connected_accounts import (
    AppServiceDep,
    ConnectCallbackServiceDep,
    MyAccountsServiceDep,
)
from eap_api.service_deps.restore_quiesce import RestoreGateDep
from eap_api.services.errors import TooManyRequests

MAX_BODY_BYTES = 16 * 1024
PERSON_ATTEMPTS_PER_MINUTE = 30
TENANT_ATTEMPTS_PER_MINUTE = 300

_route_class = guarded_json_route(max_body_bytes=MAX_BODY_BYTES, max_depth=4)
router = APIRouter(tags=["connected accounts"], route_class=_route_class)
# The provider's redirect takes no platform credential, so it is not on the guarded router (which authenticates first).
callback_router = APIRouter(tags=["connected accounts"])
PrincipalDep = Annotated[Principal, Depends(current_principal)]
Payload = Annotated[Any, Body()]

INVALID_CALLBACK_PAGE = (
    "<!doctype html><meta charset=utf-8><title>Sign-in link</title>"
    "<p>This sign-in link is no longer valid. Go back to the app and connect again.</p>"
)
_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _private(content: Any) -> JSONResponse:
    return JSONResponse(content=content, headers={"Cache-Control": "no-store"})


async def limit_attempts(principal: PrincipalDep, guard: AccountGuardDep) -> None:
    """Connect attempts and token calls, per person and per tenant."""
    for key, per_minute in (
        (f"account:{principal.tenant_id}/{principal.user_id}", PERSON_ATTEMPTS_PER_MINUTE),
        (f"accounts:{principal.tenant_id}", TENANT_ATTEMPTS_PER_MINUTE),
    ):
        wait = await run_in_threadpool(guard.acquire_key, key, per_minute)
        if wait is not None:
            raise TooManyRequests("too many connection requests; try again shortly", retry_after=int(wait) + 1)


LIMITED = [Depends(limit_attempts)]


# -- apps and clients ----------------------------------------------------------------------------------------------


@router.get("/app-directory")
async def app_directory(service: AppServiceDep, principal: PrincipalDep) -> JSONResponse:
    return JSONResponse(content=await run_in_threadpool(service.directory, principal.tenant_id))


@router.get("/apps")
async def list_apps(service: AppServiceDep, principal: PrincipalDep) -> JSONResponse:
    return JSONResponse(content=await run_in_threadpool(service.list_apps, principal.tenant_id))


@router.post("/apps", status_code=status.HTTP_201_CREATED)
async def create_integration_app(service: AppServiceDep, principal: PrincipalDep, payload: Payload = None) -> JSONResponse:
    made = await run_in_threadpool(service.create_app, principal.tenant_id, payload)
    return stamp(JSONResponse(status_code=status.HTTP_201_CREATED, content=made), made["revision"])


@router.get("/apps/{app}", responses={**etag_responses(write=False)})
async def get_app(app: str, service: AppServiceDep, principal: PrincipalDep) -> JSONResponse:
    found = await run_in_threadpool(service.get_app, principal.tenant_id, app)
    return read_response(found, found["revision"])


@router.patch("/apps/{app}", responses={**etag_responses()})
async def update_app(
    app: str, service: AppServiceDep, principal: PrincipalDep, pre: IfMatch, payload: Payload = None
) -> JSONResponse:
    changed = await run_in_threadpool(service.update_app, principal.tenant_id, app, payload, pre.expected)
    return pre.respond(changed, changed["revision"])


@router.delete("/apps/{app}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_app(app: str, service: AppServiceDep, principal: PrincipalDep) -> Response:
    await service.delete_app(principal.tenant_id, app)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/oauth-clients")
async def list_oauth_clients(service: AppServiceDep, principal: PrincipalDep) -> JSONResponse:
    return JSONResponse(content=await run_in_threadpool(service.providers, principal.tenant_id))


@router.put("/oauth-clients/{provider}", responses={**etag_responses()})
async def put_oauth_client(
    provider: str, service: AppServiceDep, principal: PrincipalDep, pre: IfMatch, payload: Payload = None
) -> JSONResponse:
    saved = await run_in_threadpool(service.put_client, principal.tenant_id, provider, payload, pre.expected)
    return pre.respond(saved, saved["revision"])


@router.get("/iam/members/{member_id}/connections")
async def member_connections(member_id: str, service: AppServiceDep, principal: PrincipalDep) -> JSONResponse:
    return JSONResponse(content=await run_in_threadpool(service.member_connections, principal.tenant_id, member_id))


@router.delete("/iam/members/{member_id}/connections", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def disconnect_member(member_id: str, service: AppServiceDep, principal: PrincipalDep) -> Response:
    await service.disconnect_member(principal.tenant_id, member_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# -- a person's own ------------------------------------------------------------------------------------------------


@router.get("/me/connections")
async def my_connections(service: MyAccountsServiceDep) -> JSONResponse:
    return _private(await run_in_threadpool(service.connections))


@router.post("/me/apps/{app}/connect", dependencies=LIMITED)
async def connect_app(app: str, service: MyAccountsServiceDep, payload: Payload = None) -> JSONResponse:
    return _private(await run_in_threadpool(service.connect, app, payload))


@router.post("/me/connect-flows/{flow_id}", dependencies=LIMITED)
async def complete_connect(flow_id: str, service: MyAccountsServiceDep, payload: Payload = None) -> JSONResponse:
    return _private(await service.complete(flow_id, payload))


@router.get("/me/apps/{app}/disconnect-preview")
async def disconnect_preview(app: str, service: MyAccountsServiceDep) -> JSONResponse:
    return _private(await run_in_threadpool(service.disconnect_preview, app))


@router.post("/me/apps/{app}/disconnect", dependencies=LIMITED)
async def disconnect_app(app: str, service: MyAccountsServiceDep, payload: Payload = None) -> JSONResponse:
    return _private(await service.disconnect_app(app, payload))


@router.post("/me/apps/{app}/accounts/{account_id}/default", status_code=status.HTTP_204_NO_CONTENT,
             response_model=None)
async def make_default_account(app: str, account_id: str, service: MyAccountsServiceDep) -> Response:
    await run_in_threadpool(service.set_default, app, account_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/me/accounts/{account_id}/check", dependencies=LIMITED)
async def check_account(account_id: str, service: MyAccountsServiceDep) -> JSONResponse:
    return _private(await service.check(account_id))


@router.post("/me/accounts/{account_id}/disconnect", dependencies=LIMITED)
async def disconnect_account(account_id: str, service: MyAccountsServiceDep) -> JSONResponse:
    return _private(await service.disconnect_account(account_id))


# -- the provider's redirect ---------------------------------------------------------------------------------------


@callback_router.get(
    "/oauth/callback",
    summary="Receive a provider's redirect after sign-in",
    response_model=None,
    responses={
        303: {"description": "To the configured return page, with `flow` and `ticket` in the fragment."},
        400: {"description": "No live connect attempt (unknown, used or expired alike)."},
        429: {"description": "Too many requests from this address."},
    },
)
async def oauth_callback(
    request: Request, service: ConnectCallbackServiceDep, guard: AccountGuardDep, gate: RestoreGateDep,
    state: Annotated[str | None, Query()] = None, code: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> Response:
    peer = client_ip(request.client.host if request.client else None, request.headers, trusted_proxies_from_env())
    wait = await run_in_threadpool(guard.acquire_ip, peer)
    if wait is not None:
        return HTMLResponse(INVALID_CALLBACK_PAGE, status_code=429, headers={**_NO_STORE, "Retry-After": str(int(wait) + 1)})
    target = None
    if not await run_in_threadpool(gate.quiesced):
        target = await run_in_threadpool(service.receive, state, code, error)
    if target is None:
        return HTMLResponse(INVALID_CALLBACK_PAGE, status_code=400, headers=_NO_STORE)
    return RedirectResponse(target, status_code=303, headers=_NO_STORE)
