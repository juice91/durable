"""Provider of the MCP OAuth service (docs/mcp-control.md, "Connect an OAuth client")."""

from __future__ import annotations

from typing import Annotated

from eap_run_store import ApiKeyStore, AuditStore, McpOAuthStore
from fastapi import Depends, Request

from eap_api.deps import (
    ApiKeyStoreDep,
    AuditStoreDep,
    IamDep,
    McpOAuthStoreDep,
    mcp_oauth_service_of,
)
from eap_api.mcp_oauth_settings import McpOAuthSettings
from eap_api.services.authz import AuthzService
from eap_api.services.mcp_oauth import McpOAuthService


def build_mcp_oauth_service(
    store: McpOAuthStore, keys: ApiKeyStore, authz: AuthzService, audit: AuditStore, settings: McpOAuthSettings
) -> McpOAuthService:
    return McpOAuthService(store, keys, authz, audit, settings)


def get_mcp_oauth_service(
    request: Request, store: McpOAuthStoreDep, keys: ApiKeyStoreDep, iam: IamDep, audit: AuditStoreDep
) -> McpOAuthService:
    """One per app: the failure counters of the code entry live in the service, so a request-scoped one would forget."""
    return mcp_oauth_service_of(
        request.app,
        lambda: build_mcp_oauth_service(store, keys, AuthzService(iam.policy), audit, McpOAuthSettings.from_env()),
    )


McpOAuthServiceDep = Annotated[McpOAuthService, Depends(get_mcp_oauth_service)]
