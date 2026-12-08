"""May a recorded identity still do something? The question behind every turn the platform starts for someone who is not
asking right now: a run subscription's delivery, and a turn a message between runs needs (docs/agents/communication.md).

Nothing recorded earlier is trusted:

- a creating API key must still exist, not revoked or expired, and its allowlists must still allow the target;
- a person must still be a member: the membership source is asked for their roles NOW (nothing cached), and none at
  all means removed;
- the policy engine is asked, for that person with those roles, whether they may do each thing needed.

An answer that cannot be had (the membership source or the engine fails) is `Unavailable`, never "allowed".
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timezone

from eap_iam import MembershipSource, Principal, ResourceRef, key_principal

from eap_api.services.authz import AuthzService
from eap_api.services.errors import Unavailable
from eap_run_store import ApiKeyStore

UNAVAILABLE = "authorization cannot be answered right now"
UNAVAILABLE_CODE = "authorization_unavailable"


async def refusal(
    keys: ApiKeyStore, membership: MembershipSource | None, authz: AuthzService, *, provider: str, tenant_id: str,
    creator_kind: str, creator_subject: str, creator_key_id: str | None, needed: Sequence[tuple[str, str, str]],
) -> tuple[str | None, frozenset[str]]:
    """(why not: `creator_removed`, `creator_revoked` or `forbidden`; or None, the person's current roles). `needed`:
    (action, resource kind, resource id), each required of the person and of the key."""
    key = None
    if creator_key_id is not None:
        key = await asyncio.to_thread(keys.get, tenant_id, creator_key_id)
        if key is None or key.revoked_at is not None or (
            key.expires_at is not None and key.expires_at <= datetime.now(timezone.utc)
        ):
            return "creator_revoked", frozenset()
    roles: frozenset[str] = frozenset()
    principals: list[Principal] = []
    if creator_kind == "user":
        if membership is not None:
            if not getattr(membership, "configured", True):
                raise Unavailable(UNAVAILABLE, code=UNAVAILABLE_CODE)
            roles = frozenset(await membership.roles_of(tenant_id, creator_subject))
            if not roles:
                return "creator_removed", roles
        # Without a source nobody records a person's roles: the engine decides on none, as it does for the
        # Architect's runs (docs/iam.md).
        principals.append(Principal(
            tenant_id=tenant_id, kind="user", subject=creator_subject, provider=provider, roles=roles,
        ))
    elif key is None:  # a run or a service that named no person
        principals.append(Principal(tenant_id=tenant_id, kind=creator_kind, subject=creator_subject, provider=provider))
    if key is not None:
        principals.insert(0, key_principal(
            tenant_id=tenant_id, key_id=key.id, provider=provider, scopes=key.scopes, agent_ids=key.agent_ids,
            workflow_ids=key.workflow_ids, memory_store_ids=key.memory_store_ids, owner=key.owner_subject, roles=roles,
        ))
    for principal in principals:
        for action, kind, resource_id in needed:
            decision = await authz.check(principal, action, ResourceRef(kind, resource_id, tenant_id))
            if not decision.allowed:
                return "forbidden", roles
    return None, roles


__all__ = ["UNAVAILABLE", "UNAVAILABLE_CODE", "refusal"]
