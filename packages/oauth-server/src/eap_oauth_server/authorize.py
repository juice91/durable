"""Validation of an authorization request against the registered client and the operator's cap."""

from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import BaseModel

from eap_oauth_server.pkce import looks_like_challenge

DEFAULT_SCOPES = frozenset({"architect"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1"})


class AuthorizeParams(BaseModel):
    response_type: str | None = None
    client_id: str | None = None
    redirect_uri: str | None = None
    state: str | None = None
    code_challenge: str | None = None
    code_challenge_method: str | None = None
    scope: str | None = None
    resource: str | None = None


class AuthorizeDecision(BaseModel):
    ok: bool
    scopes: frozenset[str] = frozenset()
    error: str | None = None
    # False: an unregistered redirect URI or an unknown client, so the answer is an error page, never a redirect.
    redirectable: bool = True


def cap_scopes(requested: frozenset[str], operator_cap: frozenset[str]) -> frozenset[str]:
    """The one place the operator's cap narrows a scope set (authorize, approve and the token provider use it)."""
    return requested & operator_cap


def client_cap(allowed_scopes: frozenset[str]) -> frozenset[str]:
    """The most a request already made, or a connection, of a client may hold now: what the client may ask for, and
    `mcp`, which is how a token passes the door whether the client lists it or not."""
    return allowed_scopes | {"mcp"}


def _refuse(error: str, *, redirectable: bool = True) -> AuthorizeDecision:
    return AuthorizeDecision(ok=False, error=error, redirectable=redirectable)


def _redirect_is_usable(uri: str, registered: tuple[str, ...], loopback_allowed: bool) -> bool:
    if uri not in registered:
        return False
    parts = urlsplit(uri)
    if parts.fragment or not parts.hostname:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS and loopback_allowed


def validate(
    params: AuthorizeParams,
    *,
    client_redirect_uris: tuple[str, ...],
    client_allowed_scopes: frozenset[str],
    operator_cap: frozenset[str],
    expected_resource: str,
    loopback_allowed: bool,
) -> AuthorizeDecision:
    if not params.redirect_uri or not _redirect_is_usable(params.redirect_uri, client_redirect_uris, loopback_allowed):
        return _refuse("invalid_request", redirectable=False)
    if params.response_type != "code":
        return _refuse("unsupported_response_type")
    if params.code_challenge_method != "S256" or not params.code_challenge or not looks_like_challenge(params.code_challenge):
        return _refuse("invalid_request")
    if params.resource != expected_resource:
        return _refuse("invalid_target")
    requested = frozenset(params.scope.split()) if params.scope and params.scope.strip() else DEFAULT_SCOPES
    allowed = cap_scopes(client_allowed_scopes, operator_cap)
    if not requested <= allowed:
        return _refuse("invalid_scope")
    return AuthorizeDecision(ok=True, scopes=requested)
