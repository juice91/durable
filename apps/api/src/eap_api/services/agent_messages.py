"""Messages between a supervising run and its background children (docs/agents/communication.md): reading a run's
history, and the permission check the worker asks for before it starts a turn a message needs."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime
from typing import Any

from eap_iam import MembershipSource
from eap_observability.redaction import log_failure

from eap_api.services import delegated_authority
from eap_api.services.access import Access, AccessBound
from eap_api.services.authz import AuthzService
from eap_api.services.delegated_authority import UNAVAILABLE, UNAVAILABLE_CODE
from eap_api.services.errors import Forbidden, NotFound, Unauthorized, Unavailable
from eap_api.services.run_access import authorize_run
from eap_run_store import AgentMessageStore, ApiKeyStore, RunStore
from eap_run_store.run_tokens import message_signing_key, verify_message_token

log = logging.getLogger("eap_api.agent_messages")

PROVIDER = "agent-message"


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _message_json(m: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": m["id"], "kind": m["kind"], "direction": m["direction"], "state": m["state"], "reason": m["reason"],
        "body": m["body"], "sender_run_id": m["sender_run_id"], "child_run_id": m["child_run_id"],
        "delivered_run_id": m["delivered_run_id"], "created_at": _iso(m["created_at"]),
        "delivered_at": _iso(m["delivered_at"]),
    }


class RunMessageService(AccessBound):
    def __init__(self, store: AgentMessageStore, run_store: RunStore, access: Access | None = None) -> None:
        self._store = store
        self._runs = run_store
        self._access = access

    def history(self, tenant_id: str, run_id: uuid.UUID, limit: int = 200) -> dict[str, Any]:
        """The messages a run sent or received, oldest first: for whoever may read the run (its events hold them too).
        NotFound for an unknown run or another tenant's."""
        self._require_run(tenant_id, run_id)
        return {"items": [_message_json(m) for m in self._store.history(tenant_id, str(run_id), limit)]}

    def children(self, tenant_id: str, run_id: uuid.UUID) -> dict[str, Any]:
        """The children the run started in the background, oldest first, with their state, messages and open question:
        those of them the caller may read. NotFound for an unknown run or another tenant's."""
        self._require_run(tenant_id, run_id)
        items = []
        for child in self._store.background_children(tenant_id, str(run_id)):
            if not all(self._may_read(tenant_id, i) for i in {child["child_run_id"], child["latest_run_id"]}):
                continue
            question = child["question"]
            items.append({
                **child,
                "created_at": _iso(child["created_at"]),
                "messages": [_message_json(m) for m in child["messages"]],
                "question": None if question is None else {**question, "deadline": _iso(question["deadline"])},
            })
        return {"items": items}

    def _require_run(self, tenant_id: str, run_id: uuid.UUID) -> None:
        run = self._runs.get_run(tenant_id, run_id)
        if run is None:
            raise NotFound("Run not found")
        authorize_run(self._access, self._runs, run)

    def _may_read(self, tenant_id: str, run_id: str) -> bool:
        try:
            self._require_run(tenant_id, uuid.UUID(run_id))
        except (Forbidden, NotFound):
            return False
        return True


class AgentMessageAuthorizationService:
    """The worker's question before it wakes a run with a message: may the sender's identity still `run` that agent?"""

    def __init__(
        self, store: AgentMessageStore, keys: ApiKeyStore, membership: MembershipSource | None, authz: AuthzService,
        secrets_key: str | None,
    ) -> None:
        self._store = store
        self._keys = keys
        self._membership = membership
        self._authz = authz
        self._secrets_key = secrets_key

    async def authorize(self, credential: str | None) -> dict[str, Any]:
        """`{allowed, reason, roles}` for the message the token names (the worker's short-lived token only)."""
        token = None
        if credential and self._secrets_key and credential.isascii():
            token = verify_message_token(message_signing_key(self._secrets_key), credential)
        if token is None:
            raise Unauthorized("an agent message token is required")
        subject = await asyncio.to_thread(self._store.authorization_subject, token.tenant_id, token.message_id)
        if subject is None:
            raise NotFound("Message not found")
        person, key_id = subject["on_behalf_of"], subject["key_id"]
        if person is not None:
            kind, who = "user", person
        elif key_id is not None:
            kind, who = "api_key", key_id
        else:  # nobody (a schedule or a webhook): the policy engine decides for the sending run
            kind, who = "service", subject["sender_run_id"]
        try:
            reason, roles = await delegated_authority.refusal(
                self._keys, self._membership, self._authz, provider=PROVIDER, tenant_id=token.tenant_id,
                creator_kind=kind, creator_subject=who, creator_key_id=key_id,
                needed=[("run", "agent", subject["agent_id"])],
            )
        except Unavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure of the source or the engine is "cannot tell"
            log_failure(
                log, "agent message permission check failed", exc, code=UNAVAILABLE_CODE, tenant_id=token.tenant_id
            )
            raise Unavailable(UNAVAILABLE, code=UNAVAILABLE_CODE) from None
        return {"allowed": reason is None, "reason": reason, "roles": sorted(roles)}


__all__ = ["AgentMessageAuthorizationService", "RunMessageService"]
