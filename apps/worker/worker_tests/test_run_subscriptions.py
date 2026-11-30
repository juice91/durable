"""Run subscriptions in the worker (docs/agents/run-subscriptions.md): the scheduled `eap.run_subscriptions` wakes the
subscribed agent once for each finished source run, in the tenant's partition of the run queue."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from datetime import datetime, timezone

import pytest
from dbos import DBOS
from eap_db.testing import delete_tenant_rows
from sqlalchemy import text

# Imported at collection, so the workflow is registered before the session worker launches DBOS.
from eap_worker.run_subscriptions import (
    RUN_SUBSCRIPTIONS_SCHEDULE_NAME,
    AuthorizationUnavailable,
    RunSubscriptionConfig,
    RunSubscriptionConfigError,
    apply_run_subscription_schedule,
    parse_verdict,
    run_subscriptions,
)
from eap_iam import Decision, PolicyUnavailable
from eap_run_store import ApiKeyStore, RunSubscriptionStore
from eap_schemas.run_queue import RUN_QUEUE_NAME
from eap_schemas.run_subscriptions import subscription_turn_run_id
from worker_tests.conftest import event_rows, wait_for, wait_terminal
from worker_tests.subscription_api import api  # noqa: F401 - fixture
from worker_tests.workflow_run_helpers import (
    agent_spec,
    canonical,
    cleanup_definitions,
    enqueue_workflow_run,
    publish_agent,
    publish_workflow,
)

SPEC = {
    "name": "Digest", "input_schema": {"type": "object"},
    "start": "now", "steps": [{"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}],
}
APP_VERSION = "m1-test"


class Bot:
    """One tenant's agent, its conversation, a routine workflow and the subscription between them."""

    def __init__(self, worker, client, tenant: str) -> None:
        self.worker, self.client, self.tenant = worker, client, tenant
        self.store = RunSubscriptionStore(worker.engine)
        self.agent_id = publish_agent(worker.engine, tenant, agent_spec("echo", name="Bot"))
        conversation, _ = worker.run_store.create_conversation(tenant, self.agent_id)
        self.conversation_id = conversation["id"]
        self.workflow_id, self.version_id = publish_workflow(worker.engine, tenant, SPEC)

    def subscribe(self, **over) -> dict:
        values = dict(
            conversation_id=self.conversation_id, agent_id=self.agent_id, workflow_id=self.workflow_id,
            schedule_id=None, on=["completed", "failed"], enabled=True, created_by="user:ann", creator_kind="user",
            creator_subject="ann", creator_key_id=None,
        )
        return self.store.create(self.tenant, **(values | over))

    def routine(self) -> uuid.UUID:
        """A real run of the routine workflow, finished by the worker."""
        run_id = enqueue_workflow_run(
            self.client, self.worker.run_store, tenant_id=self.tenant, workflow_id=self.workflow_id,
            version_id=self.version_id, input_value={}, app_version=APP_VERSION,
        )
        assert wait_terminal(self.worker.run_store, self.tenant, run_id)["status"] == "completed"
        return run_id

    def finished(self, status: str = "completed") -> uuid.UUID:
        """A finished run of the routine, written directly."""
        run_id = uuid.uuid4()
        self.worker.run_store.create_workflow_run(self.tenant, self.workflow_id, 1, canonical({}), run_id)
        ok = status == "completed"
        self.worker.run_store.finish_with_end(
            self.tenant, run_id, status, output="{}" if ok else None, error=None if ok else "ToolFailed: boom"
        )
        return run_id

    def turns(self) -> list[dict]:
        return self.worker.run_store.list_turns(self.tenant, self.conversation_id)


@pytest.fixture
def bot(worker, client, tenant, api):
    yield Bot(worker, client, tenant)
    with worker.engine.connect() as conn:
        ids = [str(r[0]) for r in conn.execute(text("SELECT id FROM runs WHERE tenant_id = :t"), {"t": tenant})]
    if ids:
        wait_for(lambda: not DBOS.list_workflows(workflow_ids=ids, status=["PENDING", "ENQUEUED"]),
                 timeout=30, what="the started runs' workflows to end")
    with worker.engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "run_subscription_deliveries", "run_subscriptions", "audit_log")
    cleanup_definitions(worker.engine, tenant)


_LOOP = asyncio.new_event_loop()
threading.Thread(target=_LOOP.run_forever, daemon=True).start()  # like DBOS's: started workflows live on it


def tick() -> dict:
    """One tick, as DBOS would start it (the workflow function on a long-lived loop, so what it starts goes on)."""
    return asyncio.run_coroutine_threadsafe(run_subscriptions(datetime.now(timezone.utc), {}), _LOOP).result(60)


def payload(turn: dict) -> dict:
    return json.loads(turn["input"].split("<run_event>\n", 1)[1].rsplit("\n</run_event>", 1)[0])


def test_a_completed_run_wakes_the_agent_exactly_once(worker, client, tenant, bot):
    sub = bot.subscribe()
    source = bot.routine()
    tick()
    turn_id = subscription_turn_run_id(sub["id"], source)
    turn = wait_terminal(worker.run_store, tenant, turn_id)
    assert turn["status"] == "completed", turn["error"]
    assert turn["conversation_id"] == bot.conversation_id and turn["agent_id"] == bot.agent_id
    data = payload(turn)
    assert data["source"] == {"kind": "workflow", "workflow_id": bot.workflow_id, "run_id": str(source), "name": "Digest"}
    assert data["status"] == "completed" and data["error"] is None and data["outcome"] is not None
    assert data["started_at"] and data["finished_at"] and data["cost_usd"] == "0"
    assert turn["output"].startswith("Echo: ")  # the agent saw it
    # Queued under the run queue's caps in the tenant's partition, not run inline by the tick.
    (queued,) = client.list_workflows(workflow_ids=[str(turn_id)])
    assert (queued.queue_name, queued.queue_partition_key) == (RUN_QUEUE_NAME, tenant)
    tick()
    tick()
    assert [t["id"] for t in bot.turns()] == [str(turn_id)]
    assert [e[2] for e in event_rows(worker.engine, turn_id)].count("run_started") == 1
    links = [e for e in event_rows(worker.engine, source) if e[2] == "subscription_delivery"]
    assert [(e[3]["state"], e[3]["turn_run_id"]) for e in links] == [("started", str(turn_id))]
    assert worker.run_store.get_run(tenant, source)["status"] == "completed"


def test_concurrent_ticks_start_one_turn(worker, tenant, bot):
    sub = bot.subscribe()
    source = bot.finished()

    async def both():
        await asyncio.gather(*(run_subscriptions(datetime.now(timezone.utc), {}) for _ in range(4)))

    asyncio.run_coroutine_threadsafe(both(), _LOOP).result(60)
    turn_id = subscription_turn_run_id(sub["id"], source)
    wait_terminal(worker.run_store, tenant, turn_id)
    assert [t["id"] for t in bot.turns()] == [str(turn_id)]
    assert [e[2] for e in event_rows(worker.engine, turn_id)].count("run_started") == 1


def test_a_failed_run_does_not_wake_a_completed_only_subscription(bot):
    bot.subscribe(on=["completed"])
    bot.finished("failed")
    tick()
    assert bot.turns() == []
    assert bot.store.deliveries(bot.tenant) == []


def test_a_deleted_agent_disables_the_subscription(worker, tenant, bot):
    sub = bot.subscribe()
    source = bot.finished()
    with worker.engine.begin() as conn:
        conn.execute(text("DELETE FROM agent_versions WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM agents WHERE tenant_id = :t"), {"t": tenant})
    tick()
    after = bot.store.get(tenant, sub["id"])
    assert (after["enabled"], after["disabled_reason"]) == (False, "agent_deleted")
    assert bot.turns() == [] and worker.run_store.get_run(tenant, source)["status"] == "completed"


def test_the_rate_cap_comes_from_the_environment(worker, tenant, bot, monkeypatch):
    monkeypatch.setenv("EAP_RUN_SUBSCRIPTION_MAX_PER_HOUR", "1")
    sub = bot.subscribe()
    first = bot.finished()
    tick()
    wait_terminal(worker.run_store, tenant, subscription_turn_run_id(sub["id"], first))
    second = bot.finished()
    tick()
    assert len(bot.turns()) == 1
    assert bot.store.deliveries(tenant, source_run_id=str(second))[0]["reason"] == "rate_limited"


class Members:
    """The API's membership source: subject -> current roles."""

    name, mutable, configured = "table", False, True

    def __init__(self, **roles: str) -> None:
        self.roles = {k: {v} for k, v in roles.items()}

    async def roles_of(self, tenant_id: str, subject: str) -> frozenset[str]:
        return frozenset(self.roles.get(subject, ()))


class RoleEngine:
    """A role-only policy: `run` needs editor or admin, `read` any role; `down` cannot answer."""

    name, transitional, features = "roles", False, frozenset()

    def __init__(self) -> None:
        self.down = False

    async def check(self, principal, action, resource):
        if self.down:
            raise PolicyUnavailable("check: 503")
        allowed = bool(principal.roles & {"admin", "editor"}) or (action == "read" and "viewer" in principal.roles)
        return Decision(allowed=allowed, reason="test")


@pytest.fixture
def iam(api):
    """ann, an editor, under a role-only engine: what the API's check reads."""
    members, engine = Members(ann="editor"), RoleEngine()
    api.use(policy=engine, membership=members)
    return members, engine


def _not_delivered(worker, bot, sub, source, reason: str) -> None:
    after = bot.store.get(bot.tenant, sub["id"])
    assert (after["enabled"], after["disabled_reason"]) == (False, reason)
    assert bot.turns() == []
    assert bot.store.deliveries(bot.tenant, source_run_id=str(source))[0]["reason"] == reason
    assert worker.run_store.get_run(bot.tenant, source)["status"] == "completed"


def test_a_removed_creator_stops_delivery_and_disables_the_subscription(worker, bot, iam):
    members, _ = iam
    sub = bot.subscribe()
    first = bot.finished()
    tick()
    wait_terminal(worker.run_store, bot.tenant, subscription_turn_run_id(sub["id"], first))
    del members.roles["ann"]  # removed from the tenant after the subscription already delivered
    second = bot.finished()
    tick()
    assert len(bot.turns()) == 1
    after = bot.store.get(bot.tenant, sub["id"])
    assert (after["enabled"], after["disabled_reason"]) == (False, "creator_removed")
    assert bot.store.deliveries(bot.tenant, source_run_id=str(second))[0]["reason"] == "creator_removed"


def test_a_downgraded_creator_stops_delivery_and_disables_the_subscription(worker, bot, iam):
    members, _ = iam
    sub = bot.subscribe()
    source = bot.finished()
    members.roles["ann"] = {"viewer"}  # may still read the source, may no longer run the agent
    tick()
    _not_delivered(worker, bot, sub, source, "forbidden")


def test_an_unavailable_policy_engine_delivers_nothing_and_is_retried(worker, tenant, bot, iam):
    _, engine = iam
    engine.down = True
    sub = bot.subscribe()
    source = bot.finished()
    tick()
    tick()
    assert bot.turns() == [] and bot.store.get(tenant, sub["id"])["enabled"] is True
    (waiting,) = bot.store.deliveries(tenant, source_run_id=str(source))
    assert (waiting["state"], waiting["reason"], waiting["attempts"]) == ("pending", "authorization_unavailable", 2)
    engine.down = False
    tick()
    turn = wait_terminal(worker.run_store, tenant, subscription_turn_run_id(sub["id"], source))
    assert turn["status"] == "completed", turn["error"]
    actor = worker.run_store.get_run_actor(tenant, uuid.UUID(turn["id"]))
    assert (actor.on_behalf_of, actor.roles) == ("ann", ("editor",))  # the roles of now


@pytest.mark.parametrize("broken", ["no_url", "no_key", "unreachable", "not_the_api"])
def test_without_an_answer_from_the_api_nothing_is_delivered(worker, tenant, bot, monkeypatch, broken, api):
    sub = bot.subscribe()
    source = bot.finished()
    if broken == "no_url":
        monkeypatch.delenv("EAP_API_INTERNAL_URL")
    elif broken == "no_key":
        monkeypatch.delenv("EAP_SECRETS_KEY")
    elif broken == "unreachable":
        monkeypatch.setenv("EAP_API_INTERNAL_URL", "http://127.0.0.1:9")
    else:
        monkeypatch.setenv("EAP_API_INTERNAL_URL", f"{api.base}/elsewhere")  # 404: an API without the check
    tick()
    assert bot.turns() == [] and bot.store.get(tenant, sub["id"])["enabled"] is True
    assert bot.store.deliveries(tenant)[0]["reason"] == "authorization_unavailable"
    monkeypatch.undo()
    monkeypatch.setenv("EAP_API_INTERNAL_URL", api.base)
    monkeypatch.setenv("EAP_SECRETS_KEY", api.secrets_key)
    tick()
    wait_terminal(worker.run_store, tenant, subscription_turn_run_id(sub["id"], source))


@pytest.mark.parametrize(
    "answer",
    [{}, {"allowed": "true"}, {"allowed": 1, "reason": None, "roles": [], "updated_at": "2026-01-01T00:00:00+00:00"},
     {"allowed": False, "reason": None, "roles": [], "updated_at": "2026-01-01T00:00:00+00:00"},
     {"allowed": True, "reason": None, "roles": "admin", "updated_at": "2026-01-01T00:00:00+00:00"},
     {"allowed": True, "reason": None, "roles": [], "updated_at": "yesterday"}, []],
)
def test_only_a_well_formed_answer_counts(answer):
    with pytest.raises(AuthorizationUnavailable):
        parse_verdict(answer)


def test_a_revoked_creator_key_disables_the_subscription(worker, tenant, bot):
    keys = ApiKeyStore(worker.engine)
    created = keys.create(tenant, name="mcp", created_by="user:ann", scopes=["manage"])
    sub = bot.subscribe(creator_kind="api_key", creator_subject=created.record.id,
                        creator_key_id=created.record.id, created_by=f"api_key:{created.record.id}")
    keys.revoke(tenant, created.record.id)
    source = bot.finished()
    tick()
    _not_delivered(worker, bot, sub, source, "creator_revoked")
    with worker.engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "api_keys")


def test_settings_come_from_the_environment_and_apply_the_schedule(worker):
    assert RunSubscriptionConfig.from_env({}) == RunSubscriptionConfig(
        schedule="*/15 * * * * *", off=False, max_per_hour=30, max_depth=3)
    assert RunSubscriptionConfig.from_env({"EAP_RUN_SUBSCRIPTIONS_TICK": "off"}).off is True
    for name, value in (("EAP_RUN_SUBSCRIPTIONS_TICK", "nonsense"), ("EAP_RUN_SUBSCRIPTION_MAX_PER_HOUR", "0"),
                        ("EAP_RUN_SUBSCRIPTION_MAX_DEPTH", "many")):
        with pytest.raises(RunSubscriptionConfigError, match=name):
            RunSubscriptionConfig.from_env({name: value})
    try:
        assert apply_run_subscription_schedule(RunSubscriptionConfig(schedule="0 0 0 1 1 *")) == "applied"
        assert DBOS.get_schedule(RUN_SUBSCRIPTIONS_SCHEDULE_NAME)["schedule"] == "0 0 0 1 1 *"
        assert apply_run_subscription_schedule(RunSubscriptionConfig(off=True)) == "removed"
        assert DBOS.get_schedule(RUN_SUBSCRIPTIONS_SCHEDULE_NAME) is None
    finally:
        DBOS.delete_schedule(RUN_SUBSCRIPTIONS_SCHEDULE_NAME)
