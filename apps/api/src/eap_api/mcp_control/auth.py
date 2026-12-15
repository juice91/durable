"""Who calls the MCP control endpoint, per request.

`Authorization: Bearer pos_<id>_<secret>` is a tenant API key with the `mcp` scope (read tools) or `manage`
(which implies it; mutation tools). A key with neither, such as an AG-UI frontend key, is refused with 403 (checked per call in `eap_api.mcp_control.server`). A
signed-in person's token works too, within their rights; the dev bearer works in EAP_AUTH_MODE=dev only, from a loopback peer. A key keeps its `agent_ids` / `workflow_ids` allowlists and its
`allowed_origins`; every request re-reads the key, so a revoked key stops at once. Nothing here logs a key.
"""

from __future__ import annotations

from typing import Any

from eap_iam import ACTION_MCP_READ, ARCHITECT_SCOPE, AuthError, RequestView

from eap_api.auth import KEY_ROUTE_KINDS, MCP_ROUTE_KINDS, AgUiPrincipal, to_agui_principal  # noqa: F401
from eap_api.deps import iam_of
from eap_observability import bind_log_context

MANAGE_SCOPE = "manage"
MCP_SCOPE = "mcp"
MISSING_MCP_SCOPE = "API key lacks the mcp scope"
PRINCIPAL_SCOPE_KEY = "eap.mcp_principal"
ARCHITECT_RUN_PREFIX = "architect-run:"


class McpAuthError(Exception):
    """A refused request: HTTP `status` and a fixed `message` (never the credential)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def has_manage(principal: AgUiPrincipal) -> bool:
    return principal.kind in ("dev", "user") or MANAGE_SCOPE in principal.scopes


def is_architect_only(principal: AgUiPrincipal) -> bool:
    """A key with the `architect` scope and no `manage` (an OAuth grant's backing key). It may call exactly the tools and
    resources tagged `architect`: every read, and of the changing tools only `agent.chat` and `approvals.decide`
    (`eap_api.mcp_control.server.register`). The backing key also holds `mcp`, which the reads need."""
    return principal.kind == "api_key" and ARCHITECT_SCOPE in principal.scopes and not has_manage(principal)


def is_architect_scoped_run(principal: AgUiPrincipal) -> bool:
    """The Architect's run of an `architect` key without `manage`: what a connected chat product's turn is. It reads, and
    the only control tools it may change something with are those in `server.ARCHITECT_RUN_CHANGES` (a workflow run
    start, and a schedule's create or change)."""
    return principal.kind == "architect_run" and ARCHITECT_SCOPE in principal.scopes and not has_manage(principal)


def oauth_ids(principal: AgUiPrincipal) -> tuple[str | None, str | None]:
    """The OAuth grant and client a request came through, from the identity plug-in's extras; None for any other caller."""
    extra = principal.iam.extra if principal.iam is not None else {}
    grant, client = extra.get("oauth_grant"), extra.get("oauth_client")
    return (None if grant is None else str(grant), None if client is None else str(client))


def is_connection_without_manage(principal: AgUiPrincipal) -> bool:
    """A chat product connected by OAuth that holds no `manage`. What is withheld from connected chat products stays
    withheld whatever else it holds: its client's scopes may have been narrowed to `mcp` since it connected."""
    return principal.kind == "api_key" and oauth_ids(principal)[0] is not None and not has_manage(principal)


def actor_id(principal: AgUiPrincipal) -> str:
    """Who the audit record names: the key id, `architect-run:<run id>`, `user:<id>` for a signed-in person or
    `dev:<user>` for the dev bearer."""
    if principal.kind == "architect_run":
        return str(principal.user_id)
    return principal.key_id or f"{principal.kind}:{principal.user_id}"


async def authenticate(
    app: Any,
    authorization: str | None,
    origin: str | None,
    *,
    headers: dict[str, str] | None = None,
    peer_host: str | None = None,
) -> AgUiPrincipal:
    """The principal of one request, or McpAuthError (401, or 403 for a disallowed origin), through the identity chain.

    `headers` (lower-cased) and `peer_host` (the TCP peer) come from the ASGI scope; the dev bearer needs the peer."""
    merged = {k.lower(): v for k, v in (headers or {}).items()}
    if authorization is not None:
        merged["authorization"] = authorization
    if origin is not None:
        merged["origin"] = origin
    view = RequestView(headers=merged, peer_host=peer_host, accepts=MCP_ROUTE_KINDS, action=ACTION_MCP_READ)
    try:
        principal = await iam_of(app).chain.authenticate(view)
    except AuthError as exc:
        raise McpAuthError(exc.status, exc.detail) from None
    bind_log_context(tenant_id=principal.tenant_id)
    return to_agui_principal(principal)
