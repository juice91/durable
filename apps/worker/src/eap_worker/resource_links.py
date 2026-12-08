"""Tell the policy engine about the resources the worker creates (docs/iam.md, "Who links a new resource").

A resource without its tenant link is invisible to everyone, so every create links it after the commit and before the
tool returns, as the API's create routes do. The owner is the one the API would name for the same run
(`eap_api.services.access.Access.register`): the person the run acts for; for a run an API key started, the key's owner
(a personal key) or the key itself; nobody for a run no person and no key started. A failure never fails the create:
it is logged, and the scheduled link reconcile (`eap_worker.link_reconcile`) adds the link (never the owner)."""

from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy.engine import Engine

from eap_iam import PolicyUnavailable, ResourceRef
from eap_run_store import ApiKeyStore, RunStore

from eap_worker.grants import policy_engine

log = logging.getLogger("eap_worker.resource_links")


def run_creator(engine: Engine, tenant_id: str, run_id: str) -> str | None:
    """The subject that owns what the run creates; None when the run records neither a person nor a key (blocking)."""
    actor = RunStore(engine).get_run_actor(tenant_id, uuid.UUID(str(run_id)))
    if actor is None:
        return None
    if actor.key_id is None:
        return actor.on_behalf_of
    key = ApiKeyStore(engine).get(tenant_id, actor.key_id)
    return (key.owner_subject if key is not None else None) or actor.key_id


async def link_created(
    engine: Engine, tenant_id: str, run_id: str | None, kind: str, resource_id: str, *, new: bool = True,
) -> None:
    """Link the resource to its tenant and, when the run just made it (`new`), make the run's creator its owner. With
    `new` False only the link is written: a replayed create heals, and a later writer never becomes an owner. One retry,
    as the API does; never raises."""
    try:
        creator = None
        if new and run_id is not None:
            creator = await asyncio.to_thread(run_creator, engine, tenant_id, run_id)
        ref = ResourceRef(kind, str(resource_id), tenant_id)
        try:
            await policy_engine().register_resource(ref, creator)
        except PolicyUnavailable:
            await policy_engine().register_resource(ref, creator)
    except Exception as exc:  # noqa: BLE001 - the resource is committed; the reconcile adds its link
        detail = exc.detail if isinstance(exc, PolicyUnavailable) else type(exc).__name__
        log.error(
            "resource not linked in the policy engine kind=%s tenant=%s run=%s id=%s (%s); the link reconcile adds it",
            kind, tenant_id, run_id, resource_id, detail,
        )


__all__ = ["link_created", "run_creator"]
