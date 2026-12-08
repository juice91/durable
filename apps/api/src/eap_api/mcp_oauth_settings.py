"""The settings of the MCP OAuth authorization server (docs/mcp-control.md, "Connect an OAuth client"), and its startup rule.

Off by default. Switched on it needs `EAP_AUTH_MODE=production` (a person must sign in to approve a connection; the dev
bearer is forgeable) and `EAP_EXTERNAL_BASE_URL` (the issuer and the resource are built from it)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from eap_schemas import settings as platform_settings

from eap_api.external_settings import external_base_url

ENABLED_ENV = "EAP_MCP_OAUTH_ENABLED"
MCP_PATH = "/api/v1/mcp"
OAUTH_PATH = "/api/v1/mcp-oauth"
WELL_KNOWN_RESOURCE_PATH = "/.well-known/oauth-protected-resource" + MCP_PATH


class McpOAuthConfigError(RuntimeError):
    """The MCP OAuth configuration refuses to start."""


@dataclass(frozen=True)
class McpOAuthSettings:
    enabled: bool
    base_url: str | None
    max_scopes: frozenset[str]
    client_admins: frozenset[str]
    access_token_seconds: int
    refresh_idle_days: int
    grant_max_days: int
    max_grants_per_tenant: int
    user_code_seconds: int
    requests_per_ip_per_minute: int

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "McpOAuthSettings":
        env = os.environ if env is None else env
        get = lambda name: platform_settings.get(name, env)  # noqa: E731
        return cls(
            enabled=bool(get(ENABLED_ENV)),
            base_url=external_base_url(env),
            max_scopes=frozenset(str(get("EAP_MCP_OAUTH_MAX_SCOPES")).split()),
            client_admins=frozenset(str(get("EAP_MCP_OAUTH_CLIENT_ADMINS") or "").split()),
            access_token_seconds=int(get("EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS")),
            refresh_idle_days=int(get("EAP_MCP_OAUTH_REFRESH_IDLE_DAYS")),
            grant_max_days=int(get("EAP_MCP_OAUTH_GRANT_MAX_DAYS")),
            max_grants_per_tenant=int(get("EAP_MCP_OAUTH_MAX_GRANTS_PER_TENANT")),
            user_code_seconds=int(get("EAP_MCP_OAUTH_USER_CODE_SECONDS")),
            requests_per_ip_per_minute=int(get("EAP_MCP_OAUTH_REQUESTS_PER_IP_PER_MINUTE")),
        )

    @property
    def resource(self) -> str:
        """The MCP control endpoint, exactly as a client must name it in `resource`."""
        return f"{self.base_url}{MCP_PATH}"

    @property
    def issuer(self) -> str:
        return f"{self.base_url}{OAUTH_PATH}"

    @property
    def protected_resource_metadata_url(self) -> str:
        return f"{self.base_url}{WELL_KNOWN_RESOURCE_PATH}"


def oauth_enabled(env: Mapping[str, str] | None = None) -> bool:
    return bool(platform_settings.get(ENABLED_ENV, env))


def check_oauth_startup(env: Mapping[str, str] | None = None, auth_mode: str | None = None) -> None:
    """Refuse OAuth switched on without production sign-in and a public base URL."""
    env = os.environ if env is None else env
    if not oauth_enabled(env):
        return
    mode = auth_mode or (env.get("EAP_AUTH_MODE") or "").strip()
    if mode != "production" or external_base_url(env) is None:
        raise McpOAuthConfigError(f"{ENABLED_ENV} needs EAP_AUTH_MODE=production and EAP_EXTERNAL_BASE_URL")
    # `mcp` is how a token passes the door and `architect` is what it is for: a cap without either serves nothing.
    if not {"mcp", "architect"} <= frozenset(str(platform_settings.get("EAP_MCP_OAUTH_MAX_SCOPES", env)).split()):
        raise McpOAuthConfigError("EAP_MCP_OAUTH_MAX_SCOPES must list at least mcp and architect")
