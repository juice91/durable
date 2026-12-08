"""The MCP OAuth authorization server's public endpoints (docs/mcp-control.md, "Connect an OAuth client"). Protocol only.

- GET  /api/v1/mcp-oauth/protected-resource, /.well-known/oauth-authorization-server, /.well-known/openid-configuration
  and, at the app root, /.well-known/oauth-protected-resource/api/v1/mcp (RFC 9728) and
  /.well-known/oauth-authorization-server/api/v1/mcp-oauth (RFC 8414)      discovery documents
- GET  /api/v1/mcp-oauth/authorize                            the page that shows the short code (or a redirect with an error)
- GET  /api/v1/mcp-oauth/requests/{id}/status?poll=<secret>   the page's poll: pending, approved (with the redirect), ...
  (no redirect when the approving browser was handed it, then `done`; see routes/mcp_oauth_consent.py)
- POST /api/v1/mcp-oauth/token, /revoke                       the client's calls (form bodies)

Registered only while `EAP_MCP_OAUTH_ENABLED` is on. Every handler takes a token from the caller's address bucket first,
before it reads any credential. No error text carries a request value; the access log carries no query string."""

from __future__ import annotations

import base64
import binascii
from typing import Annotated
from urllib.parse import parse_qsl, unquote_plus

from eap_oauth_server import metadata
from eap_oauth_server.authorize import AuthorizeParams
from eap_schemas import settings as platform_settings
from fastapi import APIRouter, Path, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from eap_api.deps import McpOAuthGuardDep
from eap_api.inbound_guard import client_ip, trusted_proxies_from_env
from eap_api.mcp_oauth_settings import MCP_PATH, McpOAuthSettings
from eap_api.routes.mcp_oauth_pages import COOKIE_NAME, authorize_page, error_page, new_nonce, page_headers
from eap_api.service_deps.mcp_oauth import McpOAuthServiceDep
from eap_api.services.mcp_oauth import AuthorizeRefused, OAuthProtocolError

router = APIRouter(prefix="/mcp-oauth", tags=["mcp-oauth"], include_in_schema=True)
well_known_router = APIRouter(tags=["mcp-oauth"])

MAX_FORM_BYTES = 8 * 1024
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


async def _gate(request: Request, guard) -> Response | None:
    """Take a token from the caller's address bucket; a 429 when there is none."""
    peer = client_ip(request.client.host if request.client else None, request.headers, trusted_proxies_from_env())
    wait = await run_in_threadpool(guard.acquire_ip, peer)
    if wait is None:
        return None
    return JSONResponse({"error": "rate_limited"}, status_code=429, headers={**_NO_STORE, "Retry-After": str(int(wait) + 1)})


def _settings() -> McpOAuthSettings:
    return McpOAuthSettings.from_env()


# ----------------------------------------------------------------------------------------------------- metadata


@router.get("/protected-resource")
@well_known_router.get("/.well-known/oauth-protected-resource" + MCP_PATH)
async def protected_resource() -> dict:
    settings = _settings()
    return metadata.protected_resource(settings.resource, settings.issuer)


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/openid-configuration")
@well_known_router.get("/.well-known/oauth-authorization-server/api/v1/mcp-oauth")
async def authorization_server() -> dict:
    return metadata.authorization_server(_settings().issuer)


# ----------------------------------------------------------------------------------------------------- authorize


@router.get("/authorize", response_class=HTMLResponse, response_model=None)
async def authorize(
    request: Request, service: McpOAuthServiceDep, guard: McpOAuthGuardDep,
    response_type: Annotated[str | None, Query(max_length=32)] = None,
    client_id: Annotated[str | None, Query(max_length=128)] = None,
    redirect_uri: Annotated[str | None, Query(max_length=2048)] = None,
    state: Annotated[str | None, Query(max_length=1024)] = None,
    code_challenge: Annotated[str | None, Query(max_length=128)] = None,
    code_challenge_method: Annotated[str | None, Query(max_length=16)] = None,
    scope: Annotated[str | None, Query(max_length=256)] = None,
    resource: Annotated[str | None, Query(max_length=2048)] = None,
) -> Response:
    nonce = new_nonce()
    limited = await _gate(request, guard)
    if limited is not None:
        return limited
    settings = _settings()
    outcome = await service.begin_authorize(AuthorizeParams(
        response_type=response_type, client_id=client_id, redirect_uri=redirect_uri, state=state,
        code_challenge=code_challenge, code_challenge_method=code_challenge_method, scope=scope, resource=resource,
    ))
    if isinstance(outcome, AuthorizeRefused):
        if outcome.redirectable and outcome.redirect_to:
            return RedirectResponse(outcome.redirect_to, status_code=302, headers=_NO_STORE)
        return HTMLResponse(
            error_page(nonce=nonce, message="The app that sent you here is not set up correctly. Go back and try again."),
            status_code=400, headers=page_headers(nonce),
        )
    studio = (str(platform_settings.get("EAP_STUDIO_URL") or "") or settings.base_url or "").rstrip("/")
    page = authorize_page(
        nonce=nonce, client_name=outcome.client_name, user_code_display=outcome.user_code_display,
        approve_url=f"{studio}/connect/approve?request={outcome.request_id}",
        status_url=f"{settings.issuer}/requests/{outcome.request_id}/status", poll_secret=outcome.poll_secret,
    )
    reply = HTMLResponse(page, headers=page_headers(nonce))
    reply.set_cookie(
        COOKIE_NAME, outcome.browser_binding_value, max_age=settings.user_code_seconds, path="/", secure=True,
        httponly=True, samesite="lax",
    )
    return reply


@router.get("/requests/{request_id}/status")
async def request_status(
    request: Request, service: McpOAuthServiceDep, guard: McpOAuthGuardDep,
    request_id: Annotated[str, Path(max_length=64)], poll: Annotated[str | None, Query(max_length=128)] = None,
) -> Response:
    limited = await _gate(request, guard)
    if limited is not None:
        return limited
    if not poll:
        return JSONResponse({"error": "not_found"}, status_code=404, headers=_NO_STORE)
    state = await service.poll(request_id, poll)
    return JSONResponse({"state": state.status, "redirect_to": state.redirect_to}, headers=_NO_STORE)


# --------------------------------------------------------------------------------------------------------- token


def _basic(request: Request) -> tuple[str, str] | None:
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("basic "):
        return None
    try:
        raw = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return ("", "")  # a malformed header is a failed client authentication, not a missing one
    ident, _, secret = raw.partition(":")
    return unquote_plus(ident), unquote_plus(secret)


async def _form(request: Request) -> dict[str, str] | None:
    """The urlencoded body as one value per name; None when it is too large, not a form, or repeats a name."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_FORM_BYTES):
        return None
    if "application/x-www-form-urlencoded" not in (request.headers.get("content-type") or ""):
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            return None
    pairs = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
    names = [name for name, _ in pairs]
    return None if len(names) != len(set(names)) else dict(pairs)


def _oauth_error(error: OAuthProtocolError) -> JSONResponse:
    headers = dict(_NO_STORE)
    if error.status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="oauth"'
    return JSONResponse(error.body, status_code=error.status, headers=headers)


@router.post("/token")
async def token(request: Request, service: McpOAuthServiceDep, guard: McpOAuthGuardDep) -> Response:
    limited = await _gate(request, guard)
    if limited is not None:
        return limited
    form = await _form(request)
    if form is None:
        return _oauth_error(OAuthProtocolError("invalid_request"))
    try:
        issued = await service.exchange(form, basic_auth=_basic(request))
    except OAuthProtocolError as error:
        return _oauth_error(error)
    return JSONResponse(
        {
            "access_token": issued.access_token, "token_type": issued.token_type, "expires_in": issued.expires_in,
            "refresh_token": issued.refresh_token, "scope": issued.scope,
        },
        headers=_NO_STORE,
    )


@router.post("/revoke")
async def revoke(request: Request, service: McpOAuthServiceDep, guard: McpOAuthGuardDep) -> Response:
    limited = await _gate(request, guard)
    if limited is not None:
        return limited
    form = await _form(request)
    await service.revoke((form or {}).get("token") or "")  # RFC 7009: the answer never says whether anything was revoked
    return Response(status_code=200, headers=_NO_STORE)
