"""May a run subscription still deliver? The question the worker asks before each delivery (docs/agents/
run-subscriptions.md, "Permissions"), answered here because the membership source and its credentials live with the API.

A subscription wakes an agent with its creator's authority, so nothing recorded at creation is trusted:

- a creating API key must still exist, not revoked or expired, and its allowlists must still allow the target;
- a person must still be a member: the membership source is asked for their roles NOW (nothing cached), and none at
  all means removed;
- the policy engine is asked, for that person with those roles, whether they may run the agent and read the source.

An answer that cannot be had (the membership source or the engine fails) is `Unavailable`, never "allowed". The
credential is a short-lived token the worker signs with a key derived from the platform secrets key
(eap_run_store.run_tokens), naming one tenant and one subscription.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from eap_iam import MembershipSource
from eap_observability.redaction import log_failure

from eap_api.services import delegated_authority
from eap_api.services.authz import AuthzService
from eap_api.services.delegated_authority import UNAVAILABLE, UNAVAILABLE_CODE
from eap_api.services.errors import NotFound, Unauthorized, Unavailable
from eap_run_store import ApiKeyStore, RunSubscriptionStore
from eap_run_store.run_tokens import subscription_signing_key, verify_subscription_token

log = logging.getLogger("eap_api.run_subscription_authorization")

PROVIDER = "run-subscription"


class RunSubscriptionAuthorizationService:
    def __init__(
        self, store: RunSubscriptionStore, keys: ApiKeyStore, membership: MembershipSource | None,
        authz: AuthzService, secrets_key: str | None,
    ) -> None:
        self._store = store
        self._keys = keys
        self._membership = membership
        self._authz = authz
        self._secrets_key = secrets_key

    async def authorize(self, credential: str | None) -> dict[str, Any]:
        """`{allowed, reason, roles, updated_at}` for the subscription the token names: `reason` why not
        (`creator_removed`, `creator_revoked`, `forbidden`), `roles` the person's current ones (the turn acts with
        them) and `updated_at` the subscription as checked."""
        token = None
        if credential and self._secrets_key and credential.isascii():
            token = verify_subscription_token(subscription_signing_key(self._secrets_key), credential)
        if token is None:
            raise Unauthorized("a run subscription token is required")
        row = await asyncio.to_thread(self._store.get, token.tenant_id, token.subscription_id)
        if row is None:
            raise NotFound("Run subscription not found")
        try:
            reason, roles = await self._refusal(row)
        except Unavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure of the source or the engine is "cannot tell"
            log_failure(
                log, "run subscription permission check failed", exc, code=UNAVAILABLE_CODE,
                tenant_id=token.tenant_id,
            )
            raise Unavailable(UNAVAILABLE, code=UNAVAILABLE_CODE) from None
        return {
            "allowed": reason is None, "reason": reason, "roles": sorted(roles),
            "updated_at": row["updated_at"].isoformat(),
        }

    async def _refusal(self, row: dict[str, Any]) -> tuple[str | None, frozenset[str]]:
        needed = [("run", "agent", row["agent_id"])]
        if row["source_run_id"] is None:
            needed.append(("read", "workflow", row["workflow_id"]))
        elif row["source_agent_id"] is not None:  # a background child: what it ran
            needed.append(("read", "agent", row["source_agent_id"]))
        else:
            needed.append(("read", "workflow", row["source_workflow_id"]))
        if row["schedule_id"] is not None:
            needed.append(("read", "schedule", row["schedule_id"]))
        return await delegated_authority.refusal(
            self._keys, self._membership, self._authz, provider=PROVIDER, tenant_id=row["tenant_id"],
            creator_kind=row["creator_kind"], creator_subject=row["creator_subject"],
            creator_key_id=row["creator_key_id"], needed=needed,
        )
