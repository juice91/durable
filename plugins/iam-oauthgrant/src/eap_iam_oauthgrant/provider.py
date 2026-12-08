"""The `oauthgrant` identity provider.

    bearer `eat_...` --hash--> access token row --> grant --> backing key --> client --> membership --> principal

Every arrow is a 401 (`invalid token`) when it finds nothing live, and a membership source that fails is a 503. The
provider never grants: the principal is the backing key's own, with its scopes narrowed to the operator's cap and to
what its client may ask for at this moment, and every existing check then runs on it. It answers None (not mine) unless OAuth is switched on, the route is
the MCP control mount (`mcp.read`) and the bearer has the shape of an access token."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from eap_iam import ACTION_MCP_READ, ROLE_ADMIN, ROLE_EDITOR, AuthError, Principal, RequestView
from eap_oauth_server.authorize import cap_scopes, client_cap
from eap_oauth_server.tokens import looks_like_access_token, sha256_hex
from eap_schemas import settings as platform_settings

PROVIDER_NAME = "oauthgrant"
INVALID_TOKEN_DETAIL = "invalid token"
MEMBERSHIP_UNAVAILABLE_DETAIL = "Membership could not be checked; try again"
# Like the API key plug-in: a removed or demoted member's connections stop within this long.
ROLES_TTL_SECONDS = 60.0
ROLES_CACHE_MAX = 1024
ENABLED_ENV = "EAP_MCP_OAUTH_ENABLED"
MAX_SCOPES_ENV = "EAP_MCP_OAUTH_MAX_SCOPES"

log = logging.getLogger(__name__)


class OAuthGrantIdentityProvider:
    name = PROVIDER_NAME
    kinds = frozenset({"api_key"})

    def __init__(
        self, oauth_store: Any, key_store: Any, env: Mapping[str, str], membership: Any = None,
        clock: Any = time.monotonic, now: Any = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._oauth = oauth_store
        self._keys = key_store
        self._env = env
        self._membership = membership if membership is not None and getattr(membership, "configured", True) else None
        self._clock = clock
        self._now = now
        self._roles: dict[tuple[str, str], tuple[float, frozenset[str]]] = {}

    async def _roles_of(self, tenant_id: str, subject: str) -> frozenset[str]:
        """The person's current roles from the membership source, cached for ROLES_TTL_SECONDS; a failing source is a 503."""
        key = (tenant_id, subject)
        now = self._clock()
        hit = self._roles.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        try:
            roles = frozenset(await self._membership.roles_of(tenant_id, subject))
        except Exception as exc:  # noqa: BLE001 - any failure of the source is "cannot tell"
            log.warning("membership lookup for an OAuth grant failed: %s", type(exc).__name__)
            raise AuthError(MEMBERSHIP_UNAVAILABLE_DETAIL, 503, www_authenticate=False) from None
        if len(self._roles) >= ROLES_CACHE_MAX:
            self._roles = {k: v for k, v in self._roles.items() if v[0] > now}
            if len(self._roles) >= ROLES_CACHE_MAX:
                self._roles.clear()
        self._roles[key] = (now + ROLES_TTL_SECONDS, roles)
        return roles

    async def authenticate(self, request: RequestView) -> Principal | None:
        if not platform_settings.get(ENABLED_ENV, self._env) or request.action != ACTION_MCP_READ:
            return None
        authorization = request.header("authorization")
        if authorization is None:
            return None
        scheme, _, credential = authorization.partition(" ")
        credential = credential.strip()
        if scheme.lower() != "bearer" or not looks_like_access_token(credential):
            return None
        return await self._principal(sha256_hex(credential))

    async def _principal(self, token_hash: str) -> Principal:
        now = self._now()
        token = await asyncio.to_thread(self._oauth.lookup_access, token_hash, now)
        if token is None:
            raise AuthError(INVALID_TOKEN_DETAIL)
        grant = await asyncio.to_thread(self._oauth.get_grant, token.tenant_id, token.grant_id)
        if grant is None or not grant.active(now):
            raise AuthError(INVALID_TOKEN_DETAIL)
        key = await asyncio.to_thread(self._keys.get, grant.tenant_id, grant.backing_key_id)
        if key is None or key.revoked_at is not None or (key.expires_at is not None and key.expires_at <= now):
            raise AuthError(INVALID_TOKEN_DETAIL)
        client = await asyncio.to_thread(self._oauth.get_client, grant.client_id)
        if client is None or not client.enabled:
            raise AuthError(INVALID_TOKEN_DETAIL)
        roles: frozenset[str] = frozenset()
        if self._membership is not None:
            roles = await self._roles_of(grant.tenant_id, grant.subject)
            if not roles & {ROLE_EDITOR, ROLE_ADMIN}:  # no longer a member, or demoted below editor
                raise AuthError(INVALID_TOKEN_DETAIL)
        cap = frozenset(str(platform_settings.get(MAX_SCOPES_ENV, self._env)).split())
        scopes = cap_scopes(cap_scopes(frozenset(key.scopes), cap), client_cap(client.allowed_scopes))
        principal = Principal(
            tenant_id=grant.tenant_id,
            kind="api_key",
            subject=key.id,
            provider=PROVIDER_NAME,
            on_behalf_of=grant.subject,
            roles=roles,
            scopes=scopes,
            agent_ids=key.agent_ids,
            workflow_ids=key.workflow_ids,
            memory_store_ids=key.memory_store_ids,
            extra={
                "oauth_grant": grant.id,
                "oauth_client": client.id,
                "consented_by": grant.subject,
                "scope_order": tuple(sorted(scopes)),
            },
        )
        await asyncio.to_thread(self._keys.touch_last_used, key.id)
        return principal
