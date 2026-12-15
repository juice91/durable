"""Whether the person behind a chat connection may still have its Architect start or schedule a workflow
(docs/mcp-control.md, "Connect an OAuth client").

The Architect's run acts with the connection's backing key, which names no person and keeps its scopes however the
person, the client or the operator's cap have changed since. So a start, and a schedule (which starts runs later by
itself), asks again, as the OAuth token's own check does for a call of the chat product: the connection is live, it
may still hold `architect`, its person is still an editor or an admin, and the policy engine lets that person run this
workflow. The key's workflow allowlist is the ordinary check of the tool itself."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

from eap_iam import ARCHITECT_SCOPE, ROLE_ADMIN, ROLE_EDITOR, MembershipSource, Principal
from eap_oauth_server.authorize import cap_scopes, client_cap
from eap_run_store import McpOAuthStore

from eap_api.mcp_oauth_settings import McpOAuthSettings
from eap_api.services.access import Access, run_sync
from eap_api.services.errors import Forbidden, Unavailable

log = logging.getLogger(__name__)

NOT_ALLOWED = "the person behind this chat connection may no longer start or schedule workflows through it"


class ArchitectRunStartService:
    def __init__(
        self, store: McpOAuthStore, membership: MembershipSource | None, access_for: Callable[[Principal], Access],
        settings: McpOAuthSettings,
    ) -> None:
        self._store = store
        self._membership = membership if membership is not None and getattr(membership, "configured", True) else None
        self._access_for = access_for
        self._settings = settings

    def require_person(self, tenant_id: str, key_id: str, scopes: Iterable[str], workflow_id: str) -> None:
        """Return when the connection backed by `key_id` may run `workflow_id` now; Forbidden otherwise (NotFound for a
        workflow its person may not see)."""
        grant = self._store.grant_of_key(tenant_id, key_id)
        if not self._settings.enabled or grant is None or not grant.active(datetime.now(timezone.utc)):
            raise Forbidden(NOT_ALLOWED, code="forbidden")
        client = self._store.get_client(grant.client_id)
        if client is None or not client.enabled:
            raise Forbidden(NOT_ALLOWED, code="forbidden")
        held = cap_scopes(cap_scopes(frozenset(scopes), self._settings.max_scopes), client_cap(client.allowed_scopes))
        if ARCHITECT_SCOPE not in held:
            raise Forbidden(NOT_ALLOWED, code="forbidden")
        roles: frozenset[str] = frozenset()
        if self._membership is not None:
            roles = self._roles_of(tenant_id, grant.subject)
            if not roles & {ROLE_EDITOR, ROLE_ADMIN}:
                raise Forbidden(NOT_ALLOWED, code="forbidden")
        person = Principal(tenant_id=tenant_id, kind="user", subject=grant.subject, provider="oauthgrant", roles=roles)
        self._access_for(person).require("run", "workflow", workflow_id)

    def _roles_of(self, tenant_id: str, subject: str) -> frozenset[str]:
        assert self._membership is not None
        source: Any = self._membership
        try:
            return frozenset(run_sync(source.roles_of, tenant_id, subject))
        except Exception as exc:  # noqa: BLE001 - any failure of the source is "cannot tell"
            log.warning("membership lookup for a connection's person failed: %s", type(exc).__name__)
            raise Unavailable("Membership could not be checked; try again", code="unavailable") from None
