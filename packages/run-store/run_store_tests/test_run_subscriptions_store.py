"""RunSubscriptionStore: subscriptions, discovery of finished source runs, and the delivery ledger."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from eap_run_store import (
    AuditLogModel,
    EventLog,
    RunActor,
    RunStore,
    RunSubscriptionStore,
    SubscriptionExists,
)
from eap_schemas.run_subscriptions import subscription_turn_run_id

AGENT_SPEC = {"name": "Bot", "instructions": "review", "model": {"provider": "test", "name": "echo"}}
HORIZON = timedelta(days=1)


class World:
    def __init__(self, engine, tenant: str) -> None:
        self.engine, self.tenant = engine, tenant
        self.runs = RunStore(engine)
        self.events = EventLog(engine)
        self.subs = RunSubscriptionStore(engine)

    def agent(self, *, spec=AGENT_SPEC, publish: bool = True) -> str:
        agent_id = str(uuid.uuid4())
        with self.engine.begin() as conn:
            conn.execute(
                text("INSERT INTO agents (id, tenant_id, name, archived, created_at, updated_at)"
                     " VALUES (:i, :t, 'Bot', false, now(), now())"),
                {"i": agent_id, "t": self.tenant},
            )
            if publish:
                conn.execute(
                    text("INSERT INTO agent_versions (id, agent_id, tenant_id, version, spec, spec_hash, created_at, created_by)"
                         " VALUES (:i, :a, :t, 1, CAST(:s AS jsonb), 'h', now(), 'tester')"),
                    {"i": str(uuid.uuid4()), "a": agent_id, "t": self.tenant, "s": json.dumps(spec)},
                )
        return agent_id

    def conversation(self, agent_id: str | None = None) -> tuple[str, str]:
        agent_id = agent_id or self.agent()
        conv, _ = self.runs.create_conversation(self.tenant, agent_id)
        return conv["id"], agent_id

    def workflow(self, name: str = "Digest") -> str:
        workflow_id = str(uuid.uuid4())
        with self.engine.begin() as conn:
            conn.execute(
                text("INSERT INTO workflows (id, tenant_id, name, archived, created_at, updated_at)"
                     " VALUES (:i, :t, :n, false, now(), now())"),
                {"i": workflow_id, "t": self.tenant, "n": name},
            )
        return workflow_id

    def subscribe(self, conversation_id: str, agent_id: str, workflow_id: str, **over):
        values = dict(
            conversation_id=conversation_id, agent_id=agent_id, workflow_id=workflow_id, schedule_id=None,
            on=["completed", "failed"], enabled=True, created_by="user:ann", creator_kind="user",
            creator_subject="ann", creator_key_id=None,
        )
        return self.subs.create(self.tenant, **(values | over))

    def run(self, workflow_id: str, *, status: str | None = "completed", output: str = '{"status":"nothing"}',
            error: str | None = None, end_data=None, **over) -> uuid.UUID:
        run_id = uuid.uuid4()
        self.runs.create_workflow_run(self.tenant, workflow_id, 1, "{}", run_id, **over)
        if status is not None:
            self.finish(run_id, status, output=output, error=error, end_data=end_data)
        return run_id

    def finish(self, run_id, status, *, output='{"status":"nothing"}', error=None, end_data=None) -> None:
        ok = status in ("completed", "skipped")
        self.runs.finish_with_end(self.tenant, run_id, status, output=output if ok else None,
                                  error=None if ok else (error or "ToolFailed: boom"), end_data=end_data)

    def discover(self, **over):
        return self.subs.discover(horizon=HORIZON, max_depth=over.pop("max_depth", 3), limit=100, tenant_id=self.tenant)

    def deliver(self, sub_id: str, **over):
        values = dict(refusal=None, roles=("editor",), checked_at=None, max_per_hour=30, pending_ttl=timedelta(hours=24))
        return self.subs.deliver_next(self.tenant, sub_id, **(values | over))

    def deliveries(self, **over):
        return self.subs.deliveries(self.tenant, **over)

    def turns(self, conversation_id: str):
        return self.runs.list_turns(self.tenant, conversation_id)

    def source_events(self, run_id):
        return [e for e in self.events.list_events(self.tenant, run_id) if e.type == "subscription_delivery"]

    def audit(self):
        with self.subs.Session() as session:
            return [(r.action, r.outcome, r.detail) for r in session.query(AuditLogModel)
                    .filter(AuditLogModel.tenant_id == self.tenant).order_by(AuditLogModel.at)]


@pytest.fixture
def world(engine):
    tenant = f"t_sub_{uuid.uuid4().hex[:10]}"
    yield World(engine, tenant)
    with engine.begin() as conn:
        for table in ("run_subscription_deliveries", "run_subscriptions", "audit_log", "execution_events",
                      "runs", "conversations", "agent_versions", "agents", "workflows"):
            if table == "runs":  # children before their parents
                conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"),
                             {"t": tenant})
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant})


@pytest.fixture
def bot(world):
    """A subscription of a conversation to a workflow: (world, subscription, conversation id, workflow id)."""
    conversation_id, agent_id = world.conversation()
    workflow_id = world.workflow()
    return world, world.subscribe(conversation_id, agent_id, workflow_id), conversation_id, workflow_id


# ---------------------------------------------------------------------------- CRUD


def test_create_get_list_update_delete_are_tenant_scoped(bot):
    world, sub, conversation_id, workflow_id = bot
    assert sub["on"] == ["completed", "failed"] and sub["enabled"] is True and sub["disabled_reason"] is None
    assert world.subs.get(world.tenant, sub["id"])["conversation_id"] == conversation_id
    assert world.subs.get("t_other", sub["id"]) is None
    assert world.subs.list("t_other") == []
    assert [s["id"] for s in world.subs.list(world.tenant, workflow_id=workflow_id)] == [sub["id"]]
    assert world.subs.list(world.tenant, conversation_id=str(uuid.uuid4())) == []
    assert world.subs.list(world.tenant, agent_ids=()) == []
    assert world.subs.update("t_other", sub["id"], enabled=False) is None
    assert world.subs.delete("t_other", sub["id"]) is False
    changed = world.subs.update(world.tenant, sub["id"], on=["cancelled"], enabled=False)
    assert changed["on"] == ["cancelled"] and changed["enabled"] is False
    assert world.subs.delete(world.tenant, sub["id"]) is True
    assert world.subs.get(world.tenant, sub["id"]) is None


def test_one_subscription_per_conversation_and_source(bot):
    world, sub, conversation_id, workflow_id = bot
    with pytest.raises(SubscriptionExists):
        world.subscribe(conversation_id, sub["agent_id"], workflow_id)
    schedule = str(uuid.uuid4())
    world.subscribe(conversation_id, sub["agent_id"], workflow_id, schedule_id=schedule)  # a different source
    with pytest.raises(SubscriptionExists):
        world.subscribe(conversation_id, sub["agent_id"], workflow_id, schedule_id=schedule)


# ---------------------------------------------------------------------------- discovery and delivery


def test_a_completed_run_starts_exactly_one_turn_however_often_it_is_processed(bot):
    world, sub, conversation_id, _ = bot
    run_id = world.run(sub["workflow_id"], output='{"status":"attention","summary":"s"}')
    world.discover()
    world.discover()
    assert world.deliver(sub["id"]) == "started"
    assert world.deliver(sub["id"]) == "none"
    world.discover()
    assert world.deliver(sub["id"]) == "none"
    (turn,) = world.turns(conversation_id)
    assert turn["id"] == str(subscription_turn_run_id(sub["id"], run_id))
    assert turn["status"] == "queued" and turn["agent_version"] == 1
    actor = world.runs.get_run_actor(world.tenant, uuid.UUID(turn["id"]))
    assert actor == RunActor(kind="service", subject=sub["id"], on_behalf_of="ann", roles=("editor",))
    payload = json.loads(turn["input"].split("<run_event>\n", 1)[1].rsplit("\n</run_event>", 1)[0])
    assert payload["source"] == {"kind": "workflow", "workflow_id": sub["workflow_id"], "run_id": str(run_id), "name": "Digest"}
    assert payload["status"] == "completed" and payload["outcome"] == {"status": "attention", "summary": "s"}
    assert payload["finished_at"].endswith("Z")
    (delivery,) = world.deliveries(source_run_id=str(run_id))
    assert (delivery["state"], delivery["turn_run_id"], delivery["depth"]) == ("started", turn["id"], 1)
    (event,) = world.source_events(run_id)
    assert event.data == {"subscription_id": sub["id"], "conversation_id": conversation_id, "state": "started",
                          "turn_run_id": turn["id"], "reason": None}
    assert ("run_subscription.deliver", "success") in [(a, o) for a, o, _ in world.audit()]
    assert world.runs.get_run(world.tenant, run_id)["status"] == "completed"
    (unstarted,) = [u for u in world.subs.unstarted_turns(horizon=HORIZON, tenant_id=world.tenant)]
    assert unstarted["run_id"] == turn["id"] and unstarted["agent_id"] == sub["agent_id"]
    assert json.loads(unstarted["spec_json"]) == AGENT_SPEC and unstarted["input"] == turn["input"]


@pytest.mark.parametrize(
    ("status", "end_data", "expected"),
    [("completed", None, "completed"), ("failed", None, "failed"), ("needs_attention", None, "failed"),
     ("skipped", None, "skipped"), ("failed", {"error_code": "run_cancelled"}, "cancelled")],
)
def test_each_terminal_status_matches_only_its_subscription_status(world, status, end_data, expected):
    conversation_id, agent_id = world.conversation()
    workflow_id = world.workflow()
    others = [s for s in ("completed", "failed", "skipped", "cancelled") if s != expected]
    miss = world.subscribe(conversation_id, agent_id, workflow_id, on=others)
    hit_conversation, _ = world.conversation(agent_id)
    hit = world.subscribe(hit_conversation, agent_id, workflow_id, on=[expected])
    world.run(workflow_id, status=status, end_data=end_data)
    world.discover()
    assert world.deliveries(subscription_id=miss["id"]) == []
    assert [d["status"] for d in world.deliveries(subscription_id=hit["id"])] == [expected]


def test_unfinished_other_and_earlier_runs_are_ignored(world):
    conversation_id, agent_id = world.conversation()
    workflow_id = world.workflow()
    world.run(workflow_id)  # finished before the subscription existed
    sub = world.subscribe(conversation_id, agent_id, workflow_id)
    world.run(workflow_id, status=None)  # still queued
    world.run(world.workflow("Other"))
    failed_handoff = world.run(workflow_id, status=None)
    world.runs.mark_enqueue_failed(world.tenant, failed_handoff)  # revivable: not finished
    world.discover()
    assert world.deliveries(subscription_id=sub["id"]) == []


def test_a_schedule_source_takes_only_that_schedules_runs(world):
    conversation_id, agent_id = world.conversation()
    workflow_id, schedule = world.workflow(), str(uuid.uuid4())
    sub = world.subscribe(conversation_id, agent_id, workflow_id, schedule_id=schedule)
    world.run(workflow_id)
    world.run(workflow_id, schedule_id=str(uuid.uuid4()))
    mine = world.run(workflow_id, schedule_id=schedule)
    world.discover()
    assert [d["source_run_id"] for d in world.deliveries(subscription_id=sub["id"])] == [str(mine)]
    world.deliver(sub["id"])
    (turn,) = world.turns(conversation_id)
    assert '"kind":"schedule"' in turn["input"] and schedule in turn["input"]


def test_a_busy_conversation_keeps_the_delivery_until_the_turn_ends(bot):
    world, sub, conversation_id, workflow_id = bot
    first, second = world.run(workflow_id), world.run(workflow_id)
    world.discover()
    assert world.deliver(sub["id"]) == "started"
    assert world.deliver(sub["id"]) == "busy"
    waiting = world.deliveries(source_run_id=str(second))[0]
    assert (waiting["state"], waiting["reason"], waiting["attempts"]) == ("pending", "conversation_busy", 1)
    world.finish(subscription_turn_run_id(sub["id"], first), "completed", output="ok")
    assert world.deliver(sub["id"]) == "started"
    assert len(world.turns(conversation_id)) == 2


def test_a_pending_delivery_expires(bot):
    world, sub, conversation_id, workflow_id = bot
    run_id = world.run(workflow_id)
    world.discover()
    assert world.deliver(sub["id"], pending_ttl=timedelta(seconds=-1)) == "skipped"
    assert world.deliveries(source_run_id=str(run_id))[0]["reason"] == "expired"
    assert world.turns(conversation_id) == []


def test_the_rate_cap_skips_with_a_reason(bot):
    world, sub, conversation_id, workflow_id = bot
    first = world.run(workflow_id)
    world.discover()
    assert world.deliver(sub["id"], max_per_hour=1) == "started"
    world.finish(subscription_turn_run_id(sub["id"], first), "completed", output="ok")
    second = world.run(workflow_id)
    world.discover()
    assert world.deliver(sub["id"], max_per_hour=1) == "skipped"
    assert world.deliveries(source_run_id=str(second))[0]["reason"] == "rate_limited"
    assert world.source_events(second)[0].data["reason"] == "rate_limited"
    assert len(world.turns(conversation_id)) == 1


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("UPDATE agents SET archived = true WHERE id = :a", "agent_archived"),
        ("DELETE FROM agent_versions WHERE agent_id = :a", "agent_not_published"),
        ("DELETE FROM conversations WHERE id = :c", "conversation_deleted"),
    ],
)
def test_a_gone_target_disables_the_subscription_and_never_touches_the_source(bot, sql, reason):
    world, sub, conversation_id, workflow_id = bot
    run_id = world.run(workflow_id)
    world.discover()
    with world.engine.begin() as conn:
        conn.execute(text(sql), {"a": sub["agent_id"], "c": conversation_id})
    assert world.deliver(sub["id"]) == "skipped"
    after = world.subs.get(world.tenant, sub["id"])
    assert after["enabled"] is False and after["disabled_reason"] == reason
    assert world.deliveries(source_run_id=str(run_id))[0]["reason"] == reason
    assert world.runs.get_run(world.tenant, run_id)["status"] == "completed"
    assert ("run_subscription.disable", "failed") in [(a, o) for a, o, _ in world.audit()]


def test_a_refusal_disables_the_subscription(bot):
    world, sub, conversation_id, workflow_id = bot
    world.run(workflow_id)
    world.discover()
    assert world.deliver(sub["id"], refusal="forbidden") == "skipped"
    assert world.subs.get(world.tenant, sub["id"])["disabled_reason"] == "forbidden"
    assert world.turns(conversation_id) == []


def test_required_request_context_disables_the_subscription(world):
    spec = AGENT_SPEC | {"context_fields": [{"name": "region", "type": "string", "required": True}]}
    conversation_id, agent_id = world.conversation(world.agent(spec=spec))
    workflow_id = world.workflow()
    sub = world.subscribe(conversation_id, agent_id, workflow_id)
    world.run(workflow_id)
    world.discover()
    assert world.deliver(sub["id"]) == "skipped"
    assert world.subs.get(world.tenant, sub["id"])["disabled_reason"] == "agent_requires_request_context"


def test_disabling_and_deleting_skip_what_is_waiting_and_enabling_starts_from_now(bot):
    world, sub, conversation_id, workflow_id = bot
    waiting = world.run(workflow_id)
    world.discover()
    world.subs.update(world.tenant, sub["id"], enabled=False)
    assert world.deliveries(source_run_id=str(waiting))[0]["reason"] == "subscription_disabled"
    while_off = world.run(workflow_id)
    world.subs.update(world.tenant, sub["id"], enabled=True)
    world.discover()
    assert world.deliveries(source_run_id=str(while_off)) == []
    later = world.run(workflow_id)
    world.discover()
    world.subs.delete(world.tenant, sub["id"])
    assert world.deliveries(source_run_id=str(later))[0]["reason"] == "subscription_deleted"
    assert world.turns(conversation_id) == []


def test_the_turn_acts_with_the_roles_the_check_answered(bot):
    world, sub, _, workflow_id = bot
    run_id = world.run(workflow_id)
    world.discover()
    assert world.deliver(sub["id"], roles=("viewer",)) == "started"
    actor = world.runs.get_run_actor(world.tenant, subscription_turn_run_id(sub["id"], run_id))
    assert (actor.on_behalf_of, actor.roles) == ("ann", ("viewer",))


def test_a_subscription_changed_since_the_check_is_not_delivered(bot):
    """The check answered for who the subscription delivered for then; a change in between needs a new check."""
    world, sub, conversation_id, workflow_id = bot
    run_id = world.run(workflow_id)
    world.discover()
    world.subs.update(world.tenant, sub["id"], enabled=True, creator={"creator_subject": "bob"})
    assert world.deliver(sub["id"], checked_at=sub["updated_at"]) == "none"
    assert world.deliveries(source_run_id=str(run_id))[0]["state"] == "pending" and world.turns(conversation_id) == []
    current = world.subs.get(world.tenant, sub["id"])
    assert world.deliver(sub["id"], checked_at=current["updated_at"]) == "started"


def test_a_deferred_delivery_stays_pending_with_the_reason(bot):
    world, sub, conversation_id, workflow_id = bot
    run_id = world.run(workflow_id)
    world.discover()
    world.subs.defer("t_other", sub["id"], "authorization_unavailable")
    world.subs.defer(world.tenant, sub["id"], "authorization_unavailable")
    waiting = world.deliveries(source_run_id=str(run_id))[0]
    assert (waiting["state"], waiting["reason"], waiting["attempts"]) == ("pending", "authorization_unavailable", 1)
    assert world.turns(conversation_id) == []
    assert world.deliver(sub["id"]) == "started"


# ---------------------------------------------------------------------------- loops


def _tool_run(world, workflow_id: str, parent: uuid.UUID) -> uuid.UUID:
    """A finished workflow run an agent turn started as a tool (a child of the turn)."""
    run_id = uuid.uuid4()
    world.runs.create_child_workflow_run(world.tenant, workflow_id, 1, "{}", run_id, parent, "call_1")
    world.finish(run_id, "completed")
    return run_id


def test_a_run_started_from_the_target_conversation_never_wakes_it(bot):
    world, sub, conversation_id, workflow_id = bot
    first = world.run(workflow_id)
    world.discover()
    world.deliver(sub["id"])
    turn = subscription_turn_run_id(sub["id"], first)
    child = _tool_run(world, workflow_id, turn)
    world.finish(turn, "completed", output="ok")
    world.discover()
    (delivery,) = world.deliveries(source_run_id=str(child))
    assert (delivery["state"], delivery["reason"]) == ("skipped", "loop")
    assert world.deliver(sub["id"]) == "none"
    assert len(world.turns(conversation_id)) == 1


def test_a_run_started_over_the_control_plane_by_a_turn_never_wakes_its_conversation(bot):
    world, sub, conversation_id, workflow_id = bot
    first = world.run(workflow_id)
    world.discover()
    world.deliver(sub["id"])
    turn = subscription_turn_run_id(sub["id"], first)
    world.finish(turn, "completed", output="ok")
    started = world.run(workflow_id, actor=RunActor(kind="run", subject=f"architect-run:{turn}"))
    world.discover()
    assert world.deliveries(source_run_id=str(started))[0]["reason"] == "loop"


def test_a_ping_pong_between_two_conversations_ends(world):
    agent = world.agent()
    first_conversation, _ = world.conversation(agent)
    second_conversation, _ = world.conversation(agent)
    a, b = world.workflow("A"), world.workflow("B")
    to_first = world.subscribe(first_conversation, agent, a)
    to_second = world.subscribe(second_conversation, agent, b)
    source = world.run(a)
    world.discover()
    world.deliver(to_first["id"])
    turn_one = subscription_turn_run_id(to_first["id"], source)
    b_run = _tool_run(world, b, turn_one)
    world.finish(turn_one, "completed", output="ok")
    world.discover()
    assert world.deliver(to_second["id"]) == "started"
    assert world.deliveries(source_run_id=str(b_run))[0]["depth"] == 2
    turn_two = subscription_turn_run_id(to_second["id"], b_run)
    back = _tool_run(world, a, turn_two)
    world.discover()
    assert world.deliveries(source_run_id=str(back))[0]["reason"] == "loop"


def test_the_chain_depth_is_capped(world):
    agent = world.agent()
    conversations = [world.conversation(agent)[0] for _ in range(3)]
    flows = [world.workflow(str(i)) for i in range(3)]
    subs = [world.subscribe(c, agent, w) for c, w in zip(conversations, flows)]
    source = world.run(flows[0])
    for hop in (0, 1):
        world.discover(max_depth=2)
        assert world.deliver(subs[hop]["id"]) == "started"
        turn = subscription_turn_run_id(subs[hop]["id"], source)
        source = _tool_run(world, flows[hop + 1], turn)
        world.finish(turn, "completed", output="ok")
    world.discover(max_depth=2)
    (delivery,) = world.deliveries(source_run_id=str(source))
    assert (delivery["state"], delivery["reason"]) == ("skipped", "depth_exceeded")


def test_eval_case_runs_never_wake_anyone(bot):
    world, sub, _, workflow_id = bot
    eval_run, case = uuid.uuid4(), uuid.uuid4()
    with world.engine.begin() as conn:
        conn.execute(
            text("INSERT INTO runs (id, tenant_id, kind, workflow_id, workflow_version, eval_suite_id, status, input,"
                 " created_at, updated_at) VALUES (:i, :t, 'eval', :w, 1, :s, 'running', '{}', now(), now())"),
            {"i": str(eval_run), "t": world.tenant, "w": workflow_id, "s": str(uuid.uuid4())},
        )
    world.runs.create_eval_workflow_child_run(world.tenant, eval_run, "case_1", workflow_id, 1, "{}", case)
    world.finish(case, "completed")
    world.discover()
    assert world.deliveries(source_run_id=str(case))[0]["reason"] == "eval_run"
    assert world.deliver(sub["id"]) == "none"


# ------------------------------------------------------------------------------- a turn id that is already used


def test_a_turn_id_that_names_another_run_delivers_nothing(engine, test_tenant):
    world = World(engine, test_tenant)
    conversation, agent = world.conversation()
    workflow = world.workflow()
    sub = world.subscribe(conversation, agent, workflow)
    source = world.run(workflow)
    world.discover()
    taken = subscription_turn_run_id(sub["id"], source)
    world.runs.create_run(test_tenant, uuid.UUID(agent), 1, "something else", taken)

    assert world.deliver(sub["id"]) == "skipped"

    (delivery,) = world.deliveries()
    assert (delivery["state"], delivery["reason"]) == ("skipped", "derived_run_mismatch")
    assert world.turns(conversation) == []
    assert world.runs.get_run(test_tenant, taken)["input"] == "something else"
