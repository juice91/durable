"""MCP OAuth access tokens behind `eap_iam.IdentityProvider`."""

from __future__ import annotations

from eap_iam import PluginContext

from eap_iam_oauthgrant.provider import OAuthGrantIdentityProvider

__all__ = ["OAuthGrantIdentityProvider", "create"]


def create(ctx: PluginContext) -> OAuthGrantIdentityProvider:
    from eap_run_store import ApiKeyStore, McpOAuthStore

    return OAuthGrantIdentityProvider(
        McpOAuthStore(ctx.engine), ApiKeyStore(ctx.engine), ctx.env, ctx.membership
    )
