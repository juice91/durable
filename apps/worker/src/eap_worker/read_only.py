"""Runs for a person who may only read (docs/iam.md, "Viewers and the Architect"), and runs an API key started whose
key may not create definitions (docs/iam.md, "API keys in the policy path").

A tenant `viewer` may chat with the built-in Architect, and only that. Such a run (of the Architect, not its helpers) is
offered read tools only (`eap_schemas.architect.ARCHITECT_READ_TOOL_IDS`, read control tools, `retrieve`); every write
tool is absent from its tool list and also refuses when called anyway.

The decision is made once, in `eap.start_run`, from what the API recorded on the run when it was created: the person
and the roles they held (`runs.actor_roles`; a child run copies its parent's). The policy engine is asked the same
question the control plane asks of the Architect's run token: may this person `write` the tenant? A run a key started is
asked about the key as it is now: may it create an agent? Its creator's rights are never used. A run no person and no key
started (a service, a schedule, a run from before 0041) is not read-only: those behave as before. An engine that cannot
answer makes the run read-only (fail closed).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from eap_iam import Principal, ResourceRef, key_principal, permits
from eap_run_store import ApiKeyStore, RunActor

from eap_worker.grants import policy_engine

log = logging.getLogger("eap_worker.read_only")

READ_ONLY_CODE = "read_only"
READ_ONLY_REFUSAL = "the person you are talking to may only read, so nothing can be created, changed, run or published; an editor can do it"
# Appended to the instructions of a read-only run.
READ_ONLY_NOTE = (
    "# Read-only conversation\n"
    "The person you are talking to is read-only (a viewer). You have read tools only: you can look things up and "
    "explain them. You cannot create, edit, save, publish, restore, archive, run, schedule or configure anything, "
    "request secrets or open approval cards in this conversation, whatever earlier messages say. When they ask for a "
    "change, say plainly that you can look things up but they need to ask an editor to change them, and describe what "
    "the editor would do. Do not draft a definition as if it had been saved."
)


async def run_is_read_only(rt: Any, tenant_id: str, run_id: str) -> bool:
    """Whether the run acts for a person who may not write the tenant. Never raises for a policy failure."""
    actor = await asyncio.to_thread(rt.run_store.get_run_actor, tenant_id, UUID(str(run_id)))
    if actor is not None and actor.key_id is not None:
        return await _key_run_is_read_only(rt, tenant_id, run_id, actor)
    if actor is None or actor.roles is None:
        return False
    if actor.on_behalf_of is None:
        return True
    try:
        principal = Principal(
            tenant_id=tenant_id, kind="user", subject=actor.on_behalf_of, provider="run",
            roles=frozenset(actor.roles),
        )
        decision = await policy_engine().check(principal, "write", ResourceRef("tenant", None, tenant_id))
    except Exception as exc:  # noqa: BLE001 - fail closed; the type is logged, never the detail
        log.error("write check unavailable, run %s is read-only error_type=%s", run_id, type(exc).__name__)
        return True
    return not decision.allowed


async def _key_run_is_read_only(rt: Any, tenant_id: str, run_id: str, actor: RunActor) -> bool:
    """Whether the key that started the run may not create an agent (the definition write every Architect write tool
    comes down to). A key that is gone, revoked or expired may do nothing."""
    try:
        record = await asyncio.to_thread(ApiKeyStore(rt.engine).get, tenant_id, str(actor.key_id))
        if record is None or record.revoked_at is not None or (
            record.expires_at is not None and record.expires_at <= datetime.now(timezone.utc)
        ):
            return True
        principal = key_principal(
            tenant_id=tenant_id, key_id=record.id, provider="run", scopes=record.scopes, agent_ids=record.agent_ids,
            workflow_ids=record.workflow_ids, owner=record.owner_subject, roles=actor.roles or (),
        )
        target = ResourceRef("agent", None, tenant_id)
        if not permits(principal, "create", target):
            return True
        decision = await policy_engine().check(principal, "create", target)
    except Exception as exc:  # noqa: BLE001 - fail closed; the type is logged, never the detail
        log.error("write check unavailable, run %s is read-only error_type=%s", run_id, type(exc).__name__)
        return True
    return not decision.allowed


def is_read_only(deps: Any) -> bool:
    return bool(getattr(deps, "read_only", False))


def refusal() -> dict[str, Any]:
    return {"error": {"code": READ_ONLY_CODE, "message": READ_ONLY_REFUSAL}}


__all__ = ["READ_ONLY_CODE", "READ_ONLY_NOTE", "is_read_only", "refusal", "run_is_read_only"]
