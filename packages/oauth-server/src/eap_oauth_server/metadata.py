"""The discovery documents: RFC 9728 (protected resource) and RFC 8414 (authorization server)."""

from __future__ import annotations

from typing import Any

SCOPES_SUPPORTED = ["architect"]
TOKEN_AUTH_METHODS = ["none", "client_secret_post", "client_secret_basic"]


def protected_resource(resource: str, issuer: str) -> dict[str, Any]:
    return {
        "resource": resource,
        "authorization_servers": [issuer],
        "scopes_supported": list(SCOPES_SUPPORTED),
        "bearer_methods_supported": ["header"],
    }


def authorization_server(issuer: str) -> dict[str, Any]:
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/authorize",
        "token_endpoint": f"{issuer}/token",
        "revocation_endpoint": f"{issuer}/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(TOKEN_AUTH_METHODS),
        "scopes_supported": list(SCOPES_SUPPORTED),
        "authorization_response_iss_parameter_supported": True,
    }
