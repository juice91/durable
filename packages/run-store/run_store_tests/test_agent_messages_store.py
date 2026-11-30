"""AgentMessageStore: who may send, safe-point claims, reopening a finished child, exactly-once and limits."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from eap_run_store import AgentMessageStore, EventLog, RunActor, RunStore, RunSubscriptionStore
from eap_schemas.agent_messages import follow_up_turn_run_id, message_id
from eap_schemas.run_subscriptions import child_subscription_id

AGENT_SPEC = {"name": "Helper", "instructions": "help", "model": {"provider": "test", "name": "echo"}}
ANN = RunActor(kind="user", subject="ann", on_behalf_of="ann", roles=("editor",))
BOB = RunActor(kind="user", subject="bob", on_behalf_of="bob", roles=("editor",))


class World:
    def __init__(self, engine, tenant: str) -> None:
        self.engine, self.tenant = engine, tenant
        self.runs = RunStore(engine)
        self.events = EventLog(engine)
        self.messages = AgentMessageStore(engine)

    def agent(self, name: str = "Helper") -> str:
        agent_id = str(uuid.uuid4())
        with self.engine.begin() as conn:
            conn.execute(
                text("INSERT INTO agents (id, tenant_id, name, archived, created_at, updated_at)"
                     " VALUES (:i, :t, :n, false, now(), now())"),
                {"i": agent_id, "t": self.tenant, "n": name},
            )
            conn.execute(
                text("INSERT INTO agent_versions (id, agent_id, tenant_id, version, spec, spec_hash, created_at, created_by)"
                     " VALUES (:i, :a, :t, 1, CAST(:s AS jsonb), 'h', now(), 'tester')"),
                {"i": str(uuid.uuid4()), "a": agent_id, "t": self.tenant, "s": json.dumps(AGENT_SPEC)},
            )
        return agent_id

    def parent(self, actor: RunActor | None = ANN, *, conversation: str | None = None, agent: str | None = None) -> str:
        run_id = uuid.uuid4()
        if conversation is None:
            self.runs.create_run(self.tenant, agent or self.agent("Boss"), 1, "supervise", run_id, actor=actor)
        else:
            self.runs.create_turn(self.tenant, conversation, 1, "supervise", run_id, actor=actor)
        self.runs.mark_running(self.tenant, run_id)
        return str(run_id)

    def conversation(self) -> tuple[str, str]:
        agent = self.agent("Boss")
        conv, _ = self.runs.create_conversation(self.tenant, agent)
        return conv["id"], agent

    def child(self, parent: str, *, agent: str | None = None, status: str = "running") -> str:
        agent = agent or self.agent()
        child = uuid.uuid4()
        self.runs.create_child_agent_run(self.tenant, agent, 1, "the task", child, parent, f"call_{child.hex[:6]}")
        self.messages.link_child(self.tenant, parent, str(child), agent)
        if status != "queued":
            self.runs.mark_running(self.tenant, child)
        if status not in ("queued", "running"):
            self.finish(str(child), status)
        return str(child)

    def finish(self, run_id: str, status: str = "completed", **end) -> None:
        ok = status == "completed"
        self.runs.finish_with_end(
            self.tenant, uuid.UUID(run_id), status, output="done" if ok else None,
            error=None if ok else "ToolFailed: boom", end_data=end or None,
        )

    def send(self, sender: str, child: str, body: str = "hurry up", call: str | None = None) -> dict:
        return self.messages.send(
            self.tenant, sender_run_id=sender, tool_call_id=call or uuid.uuid4().hex, child_run_id=child, body=body
        )

    def reopen(self, child: str, **over) -> str:
        (waiting,) = [w for w in self.messages.waiting_threads(tenant_id=self.tenant) if w["child_run_id"] == child]
        values = dict(message=waiting["message_id"], refusal=None, roles=("editor",), max_turns_per_hour=30)
        return self.messages.reopen(self.tenant, child, **(values | over))

    def run(self, run_id: str) -> dict:
        return self.runs.get_run(self.tenant, uuid.UUID(run_id))

    def of_type(self, run_id: str, type_: str) -> list[dict]:
        return [e.data for e in self.events.list_events(self.tenant, uuid.UUID(run_id)) if e.type == type_]


@pytest.fixture
def world(engine):
    tenant = f"t_msg_{uuid.uuid4().hex[:10]}"
    yield World(engine, tenant)
    with engine.begin() as conn:
        for table in ("run_subscription_deliveries", "run_subscriptions", "agent_messages", "agent_links",
                      "audit_log", "execution_events"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"), {"t": tenant})
        for table in ("runs", "conversations", "agent_versions", "agents"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant})


# ---------------------------------------------------------------------------- send


def test_the_parent_sends_and_the_message_is_an_event_of_the_sender(world):
    parent = world.parent()
    child = world.child(parent)
    result = world.send(parent, child, "hurry up", call="c1")
    assert result == {"ok": True, "message_id": message_id(parent, "c1")}
    assert world.of_type(parent, "agent_message_sent") == [{
        "message_id": result["message_id"], "kind": "send", "direction": "to_child", "peer_run_id": child,
        "body": "hurry up",
    }]
    (stored,) = world.messages.history(world.tenant, child)
    assert stored["state"] == "queued" and stored["sender_run_id"] == parent


def test_the_same_tool_call_is_the_same_message(world):
    parent = world.parent()
    child = world.child(parent)
    first, again = world.send(parent, child, call="c1"), world.send(parent, child, call="c1")
    assert first == again
    assert len(world.messages.history(world.tenant, parent)) == 1
    assert len(world.of_type(parent, "agent_message_sent")) == 1


@pytest.mark.parametrize("who", ["stranger", "other_identity", "other_tenant", "not_an_id"])
def test_only_the_run_that_started_the_child_may_send(world, who):
    conversation, boss = world.conversation()
    parent = world.parent(conversation=conversation)
    child = world.child(parent)
    world.finish(parent)
    if who == "stranger":
        result = world.send(world.parent(), child)
    elif who == "other_identity":  # a later turn of the same conversation, by another person
        result = world.send(world.parent(BOB, conversation=conversation), child)
    elif who == "other_tenant":
        result = world.messages.send(
            "t_other", sender_run_id=parent, tool_call_id="c", child_run_id=child, body="hi"
        )
    else:
        result = world.send(parent, "../etc")
    assert result == {"ok": False, "code": "agent_message_unknown_child"}
    assert world.messages.history(world.tenant, child) == []


def test_a_later_turn_of_the_parent_conversation_by_the_same_person_may_send(world):
    conversation, _ = world.conversation()
    parent = world.parent(conversation=conversation)
    child = world.child(parent)
    world.finish(parent)
    assert world.send(world.parent(conversation=conversation), child)["ok"]


def test_a_key_started_parent_needs_the_same_key(world):
    conversation, _ = world.conversation()
    key = RunActor(kind="api_key", subject="k1", key_id="k1")
    parent = world.parent(key, conversation=conversation)
    child = world.child(parent)
    assert world.run(child)["id"] == child
    world.finish(parent)
    other = world.parent(RunActor(kind="api_key", subject="k2", key_id="k2"), conversation=conversation)
    assert world.send(other, child)["code"] == "agent_message_unknown_child"
    world.finish(other)
    assert world.send(world.parent(key, conversation=conversation), child)["ok"]


def test_limits(world):
    parent = world.parent()
    child = world.child(parent)
    assert world.send(parent, child, "x" * 8193)["code"] == "agent_message_too_large"
    assert world.send(parent, child, "   ")["code"] == "agent_message_empty"
    for _ in range(20):
        assert world.send(parent, child)["ok"]
    assert world.send(parent, child)["code"] == "agent_message_queue_full"
    world.messages.claim(world.tenant, child, 0)
    assert world.send(parent, child)["code"] == "agent_message_limit"


def test_a_cancelled_child_is_not_reopened(world):
    parent = world.parent()
    child = world.child(parent)
    world.runs.cancel_run_tree(world.tenant, child)
    assert world.send(parent, child)["code"] == "agent_message_child_cancelled"


# ---------------------------------------------------------------------------- the safe point


def test_a_safe_point_takes_what_waits_once_and_a_repeat_returns_the_same(world):
    parent = world.parent()
    child = world.child(parent)
    world.send(parent, child, "one")
    world.send(parent, child, "two")
    first = world.messages.claim(world.tenant, child, 1)
    assert [m["body"] for m in first] == ["one", "two"]
    world.send(parent, child, "three")  # arrived after the claim: a re-run of the step must not change its answer
    assert world.messages.claim(world.tenant, child, 1) == first
    assert [m["body"] for m in world.messages.claim(world.tenant, child, 2)] == ["three"]
    assert world.messages.claim(world.tenant, child, 3) == []


def test_only_the_child_has_an_inbox_and_an_ended_run_takes_nothing(world):
    parent = world.parent()
    child = world.child(parent)
    assert world.messages.has_inbox(world.tenant, child)
    assert not world.messages.has_inbox(world.tenant, parent)  # a parent's inbox follows its spec, not its links
    world.send(parent, child)
    assert world.messages.claim(world.tenant, parent, 0) == []
    world.finish(child)
    assert world.messages.claim(world.tenant, child, 1) == []


# ---------------------------------------------------------------------------- reopen


def test_a_busy_child_is_not_waiting(world):
    parent = world.parent()
    child = world.child(parent, status="queued")
    world.send(parent, child)
    assert world.messages.waiting_threads(tenant_id=world.tenant) == []


def test_sending_to_a_finished_child_reopens_it_in_its_own_conversation(world):
    parent = world.parent()
    child = world.child(parent, status="completed")
    with world.engine.begin() as conn:
        conn.execute(text("UPDATE runs SET grant_set = '{\"enforced\": true}' WHERE id = :i"), {"i": child})
    world.send(parent, child, "one more thing", call="a")
    world.send(parent, child, "and another", call="b")
    assert world.reopen(child) == "started"
    original = world.run(child)
    assert original["turn"] == 1 and original["conversation_id"]
    turns = world.runs.list_turns(world.tenant, original["conversation_id"])
    assert [t["turn"] for t in turns] == [1, 2]
    turn = turns[1]
    assert turn["id"] == follow_up_turn_run_id(message_id(parent, "a")) and turn["status"] == "queued"
    assert turn["agent_id"] == original["agent_id"] and turn["agent_version"] == 1
    assert "one more thing" in turn["input"] and "and another" in turn["input"]
    assert "previous_task" not in turn["input"]
    actor = world.runs.get_run_actor(world.tenant, uuid.UUID(turn["id"]))
    assert actor.on_behalf_of == "ann" and actor.roles == ("editor",)
    assert world.runs.get_grant_set(world.tenant, uuid.UUID(turn["id"])) == {"enforced": True}
    assert world.messages.waiting_threads(tenant_id=world.tenant) == []
    (unstarted,) = world.messages.unstarted_turns(tenant_id=world.tenant)
    assert unstarted["run_id"] == turn["id"] and unstarted["input"] == turn["input"]
    carried = world.messages.claim(world.tenant, turn["id"], 0)  # queued turns have not ended: they take their input's
    assert [(m["body"], m["in_input"]) for m in carried] == [("one more thing", True), ("and another", True)]


def test_the_next_message_reopens_the_same_conversation_and_a_failed_turn_repeats_its_task(world):
    parent = world.parent()
    child = world.child(parent, status="failed")
    world.send(parent, child, "try again")
    assert world.reopen(child) == "started"
    conversation = world.run(child)["conversation_id"]
    second = world.runs.list_turns(world.tenant, conversation)[1]
    assert "the task" in second["input"] and "previous_task" in second["input"]
    assert world.messages.has_inbox(world.tenant, second["id"])
    world.finish(second["id"])
    world.send(parent, child, "and now?")
    assert world.reopen(child) == "started"
    assert [t["turn"] for t in world.runs.list_turns(world.tenant, conversation)] == [1, 2, 3]


def test_a_message_waits_while_a_turn_of_the_thread_runs_and_is_claimed_there(world):
    parent = world.parent()
    child = world.child(parent, status="completed")
    world.send(parent, child, "first")
    world.reopen(child)
    turn = world.runs.list_turns(world.tenant, world.run(child)["conversation_id"])[1]["id"]
    world.runs.mark_running(world.tenant, uuid.UUID(turn))
    world.send(parent, child, "second")
    assert world.messages.waiting_threads(tenant_id=world.tenant) == []
    assert [m["body"] for m in world.messages.claim(world.tenant, turn, 1)] == ["second"]


def test_a_reopen_is_not_repeated(world):
    parent = world.parent()
    child = world.child(parent, status="completed")
    world.send(parent, child)
    (waiting,) = world.messages.waiting_threads(tenant_id=world.tenant)
    values = dict(message=waiting["message_id"], refusal=None, roles=("editor",), max_turns_per_hour=30)
    assert world.messages.reopen(world.tenant, child, **values) == "started"
    assert world.messages.reopen(world.tenant, child, **values) == "none"
    assert len(world.runs.list_turns(world.tenant, world.run(child)["conversation_id"])) == 2


@pytest.mark.parametrize("why", ["forbidden", "agent_archived", "rate_limited", "agent_message_child_cancelled"])
def test_a_refused_reopen_marks_the_message_undeliverable_and_tells_the_sender(world, why):
    parent = world.parent()
    child = world.child(parent, status="completed")
    over: dict = {}
    if why == "rate_limited":
        world.send(parent, child)
        world.reopen(child)
        world.finish(world.runs.list_turns(world.tenant, world.run(child)["conversation_id"])[1]["id"])
        over["max_turns_per_hour"] = 1
    result = world.send(parent, child, "late", call="late")
    assert result["ok"]
    if why == "forbidden":
        over["refusal"] = "forbidden"
    if why == "agent_archived":
        with world.engine.begin() as conn:
            conn.execute(text("UPDATE agents SET archived = true WHERE id = :a"), {"a": world.run(child)["agent_id"]})
    if why == "agent_message_child_cancelled":  # cancelled after the message was accepted
        world.runs.finish_with_end(world.tenant, uuid.UUID(child), "failed", error="x")
        with world.engine.begin() as conn:
            conn.execute(
                text("UPDATE execution_events SET data = data || '{\"error_code\": \"run_cancelled\"}'"
                     " WHERE run_id = :r AND event_key = 'end'"),
                {"r": child},
            )
    assert world.reopen(child, **over) == "undeliverable"
    mid = result["message_id"]
    assert {"message_id": mid, "reason": why} in world.of_type(parent, "agent_message_undelivered")
    assert [m["state"] for m in world.messages.history(world.tenant, parent) if m["id"] == mid] == ["undeliverable"]


def test_a_message_that_waited_too_long_expires(world):
    parent = world.parent()
    child = world.child(parent, status="queued")
    world.send(parent, child)
    assert world.messages.expire(tenant_id=world.tenant) == 0
    assert world.messages.expire(ttl=timedelta(0), tenant_id=world.tenant) == 1
    assert world.of_type(parent, "agent_message_undelivered")[0]["reason"] == "expired"


def test_the_senders_events_are_written_after_it_ended(world):
    parent = world.parent()
    child = world.child(parent, status="queued")
    world.send(parent, child)
    world.finish(parent)
    world.messages.expire(ttl=timedelta(0), tenant_id=world.tenant)
    assert len(world.of_type(parent, "agent_message_undelivered")) == 1


# ---------------------------------------------------------------------------- ask and reply


def ask(world, child: str, question: str = "which?", *, call: str = "q1", needs_person: bool = False,
        timeout: timedelta = timedelta(hours=1)) -> dict:
    return world.messages.ask(
        world.tenant, run_id=child, tool_call_id=call, question=question, needs_person=needs_person,
        reply_timeout=timeout,
    )


def reply(world, sender: str, qid: str, body: str = "this one") -> dict:
    return world.messages.reply(world.tenant, sender_run_id=sender, question_id=qid, body=body)


def test_a_question_waits_for_the_parent_and_reaches_its_safe_point(world):
    parent = world.parent()
    child = world.child(parent)
    asked = ask(world, child)
    assert asked["ok"] and asked["route"] == "parent"
    assert ask(world, child) == asked  # the same call is the same question
    (seen,) = world.messages.claim(world.tenant, parent, 2)
    assert (seen["kind"], seen["direction"], seen["body"]) == ("question", "to_parent", "which?")
    assert world.messages.poll_question(world.tenant, asked["message_id"], expired=False)["status"] == "waiting"


def test_one_reply_from_the_parent_and_nothing_after_it(world):
    parent = world.parent()
    child = world.child(parent)
    qid = ask(world, child)["message_id"]
    first = reply(world, parent, qid)
    assert first["ok"] and first["child_run_id"] == child
    assert reply(world, parent, qid) == first  # a replayed call
    assert reply(world, parent, qid, "another")["code"] == "agent_question_closed"
    found = world.messages.poll_question(world.tenant, qid, expired=True)  # the answer beats the deadline
    assert found["status"] == "answered" and found["body"] == "this one"
    assert world.messages.claim(world.tenant, child, 1) == []  # a reply is never a safe-point message
    assert world.messages.waiting_threads(tenant_id=world.tenant) == []
    assert world.messages.claim(world.tenant, parent, 3) == []  # an answered question is not shown again


@pytest.mark.parametrize("who", ["stranger", "the_child", "other_identity", "other_tenant"])
def test_only_the_parent_may_reply(world, who):
    conversation, _ = world.conversation()
    parent = world.parent(conversation=conversation)
    child = world.child(parent)
    qid = ask(world, child)["message_id"]
    if who == "stranger":
        result = reply(world, world.parent(), qid)
    elif who == "the_child":
        result = reply(world, child, qid)
    elif who == "other_identity":
        world.finish(parent)
        result = reply(world, world.parent(BOB, conversation=conversation), qid)
    else:
        result = world.messages.reply("t_other", sender_run_id=parent, question_id=qid, body="x")
    assert result == {"ok": False, "code": "agent_question_unknown"}


def test_a_question_goes_to_a_person_when_it_needs_one_or_the_parent_is_gone(world):
    parent = world.parent()
    child = world.child(parent)
    needs = ask(world, child, needs_person=True)
    assert needs["route"] == "person"
    assert reply(world, parent, needs["message_id"])["code"] == "agent_question_closed"
    assert world.messages.claim(world.tenant, parent, 0) == []
    world.finish(parent)
    gone = ask(world, child, call="q2")
    assert gone["route"] == "person"
    assert [e["reason"] for e in world.of_type(child, "agent_question_escalated")] == ["needs_person", "parent_gone"]


def test_an_open_question_follows_a_parent_that_ends_and_a_deadline_escalates_once(world):
    parent = world.parent()
    child = world.child(parent)
    qid = ask(world, child)["message_id"]
    assert world.messages.escalate_orphaned(tenant_id=world.tenant) == []
    world.finish(parent)
    assert world.messages.escalate_orphaned(tenant_id=world.tenant) == [{"tenant_id": world.tenant, "run_id": child}]
    assert world.messages.escalate_orphaned(tenant_id=world.tenant) == []
    assert world.messages.poll_question(world.tenant, qid, expired=True) == {"status": "person"}
    assert len(world.of_type(child, "agent_question_escalated")) == 1
    rid = world.messages.answer_by_person(world.tenant, qid, "yes")
    assert world.messages.answer_by_person(world.tenant, qid, "yes") == rid
    assert world.messages.poll_question(world.tenant, qid, expired=False)["body"] == "yes"


def test_an_idle_parent_conversation_is_woken_with_its_questions(world):
    conversation, boss = world.conversation()
    parent = world.parent(conversation=conversation, agent=boss)
    child = world.child(parent)
    qid = ask(world, child)["message_id"]
    assert world.messages.waiting_parents(tenant_id=world.tenant) == []  # the parent's turn is under way
    world.finish(parent)
    (waiting,) = world.messages.waiting_parents(tenant_id=world.tenant)
    assert waiting["message_id"] == qid
    assert world.messages.authorization_subject(world.tenant, qid)["agent_id"] == boss
    result = world.messages.wake_parent(
        world.tenant, conversation, message=qid, refusal=None, roles=("editor",), max_turns_per_hour=30
    )
    assert result == {"outcome": "started", "wake": []}
    turn = world.runs.list_turns(world.tenant, conversation)[-1]
    assert turn["id"] == follow_up_turn_run_id(qid) and "reply_to_child" in turn["input"]
    assert reply(world, turn["id"], qid)["ok"]


def test_a_refused_parent_turn_sends_the_question_to_a_person(world):
    conversation, boss = world.conversation()
    parent = world.parent(conversation=conversation, agent=boss)
    child = world.child(parent)
    qid = ask(world, child)["message_id"]
    world.finish(parent)
    result = world.messages.wake_parent(
        world.tenant, conversation, message=qid, refusal="creator_removed", roles=(), max_turns_per_hour=30
    )
    assert result == {"outcome": "escalated", "wake": [child]}
    assert world.of_type(child, "agent_question_escalated")[0]["reason"] == "forbidden"
    assert len(world.runs.list_turns(world.tenant, conversation)) == 1


def test_questions_are_limited(world):
    child = world.child(world.parent())
    for n in range(5):
        assert ask(world, child, call=f"q{n}")["ok"]
    assert ask(world, child, call="q6")["code"] == "agent_question_limit"
    assert ask(world, world.parent())["code"] == "agent_question_not_available"


# ---------------------------------------------------------------------------- done and escalation


def test_a_child_of_a_conversation_parent_is_subscribed_to_with_the_parents_identity(world):
    conversation, boss = world.conversation()
    parent = world.parent(conversation=conversation, agent=boss)
    child = world.child(parent)
    subs = RunSubscriptionStore(world.engine)
    row = subs.get(world.tenant, str(child_subscription_id(child)))
    assert (row["conversation_id"], row["agent_id"], row["source_run_id"]) == (conversation, boss, child)
    assert row["workflow_id"] is None and row["source_agent_id"] == world.run(child)["agent_id"]
    assert (row["creator_kind"], row["creator_subject"], row["creator_key_id"]) == ("user", "ann", None)
    assert row["on"] == ["completed", "failed", "skipped", "cancelled"]
    assert subs.list(world.tenant) == []  # the platform's own: not a subscription a person manages
    world.messages.link_child(world.tenant, parent, child, row["source_agent_id"])  # a replayed step
    assert world.of_type(child, "subscription_delivery") == []


def test_a_parent_without_a_conversation_gets_no_subscription_but_one_notice(world):
    parent = world.parent()
    child = world.child(parent)
    assert RunSubscriptionStore(world.engine).get(world.tenant, str(child_subscription_id(child))) is None
    assert world.messages.notify_parents(tenant_id=world.tenant) == 0  # not ended
    world.finish(child, "failed")
    assert world.messages.notify_parents(tenant_id=world.tenant) == 1
    assert world.messages.notify_parents(tenant_id=world.tenant) == 0
    (notice,) = world.messages.claim(world.tenant, parent, 1)
    assert notice["kind"] == "notice" and '"status":"failed"' in notice["body"] and "boom" in notice["body"]


def test_a_notice_the_parent_never_read_is_given_up_when_it_ends(world):
    parent = world.parent()
    child = world.child(parent, status="completed")
    world.messages.notify_parents(tenant_id=world.tenant)
    world.finish(parent)
    world.messages.notify_parents(tenant_id=world.tenant)
    assert world.of_type(child, "agent_message_undelivered")[0]["reason"] == "parent_gone"


def test_one_conversation_is_woken_by_its_children_at_most_so_often_an_hour(world):
    conversation, boss = world.conversation()
    parent = world.parent(conversation=conversation, agent=boss)
    first, second = world.child(parent, status="completed"), world.child(parent, status="completed")
    world.finish(parent)
    subs = RunSubscriptionStore(world.engine)
    subs.discover(horizon=timedelta(days=1), max_depth=3, limit=10, tenant_id=world.tenant)
    outcomes = []
    for child in (first, second):
        outcomes.append(subs.deliver_next(
            world.tenant, str(child_subscription_id(child)), refusal=None, roles=("editor",), checked_at=None,
            max_per_hour=1, pending_ttl=timedelta(hours=24),
        ))
        for turn in world.runs.list_turns(world.tenant, conversation):
            if turn["status"] == "queued":
                world.finish(turn["id"])
    assert outcomes == ["started", "skipped"]
    assert subs.deliveries(world.tenant, source_run_id=second)[0]["reason"] == "rate_limited"


# ---------------------------------------------------------------------------- what Studio shows


def test_a_runs_background_children_with_their_state_messages_and_open_question(world):
    parent = world.parent()
    helper = world.agent("Research helper")
    child = world.child(parent, agent=helper)
    world.send(parent, child, "also the charger")
    asked = ask(world, child, "which one?", needs_person=True)
    world.events.append_approval_waiting(
        world.tenant, uuid.UUID(child), "tool", "q1",
        {"tool_call_id": "q1", "tool_name": "ask_parent", "args": {"question": "which one?"},
         "deadline": datetime.now(timezone.utc) + timedelta(hours=1)},
    )
    (found,) = world.messages.background_children(world.tenant, parent)
    assert (found["child_run_id"], found["kind"], found["name"], found["agent_id"]) == (
        child, "agent", "Research helper", helper
    )
    assert found["task"] == "the task" and found["active_run_id"] == child and found["latest_run_id"] == child
    assert found["status"] == "waiting_approval"
    assert [(m["kind"], m["direction"], m["body"]) for m in found["messages"]] == [
        ("send", "to_child", "also the charger"), ("question", "to_parent", "which one?")
    ]
    question = found["question"]
    assert question["message_id"] == asked["message_id"] and question["route"] == "person"
    assert (question["body"], question["run_id"], question["approval_key"]) == ("which one?", child, "q1")


def test_a_finished_or_reopened_child_names_the_run_that_is_active(world):
    parent = world.parent()
    child = world.child(parent, status="completed")
    (found,) = world.messages.background_children(world.tenant, parent)
    assert found["active_run_id"] is None and found["status"] == "completed" and found["question"] is None
    world.send(parent, child, "again")
    world.reopen(child)
    turn = world.runs.list_turns(world.tenant, world.run(child)["conversation_id"])[1]["id"]
    (found,) = world.messages.background_children(world.tenant, parent)
    assert found["active_run_id"] == turn and found["latest_run_id"] == turn and found["status"] == "queued"


def test_an_answered_question_is_not_open_and_other_runs_and_tenants_see_no_children(world):
    parent = world.parent()
    child = world.child(parent)
    qid = ask(world, child)["message_id"]
    (found,) = world.messages.background_children(world.tenant, parent)
    assert found["question"]["route"] == "parent" and found["question"]["approval_key"] is None
    reply(world, parent, qid)
    assert world.messages.background_children(world.tenant, parent)[0]["question"] is None
    assert world.messages.background_children(world.tenant, child) == []
    assert world.messages.background_children("t_other", parent) == []


def test_the_context_of_a_question_that_went_to_a_person(world):
    parent = world.parent(agent=(boss := world.agent("Boss")))
    helper = world.agent("Research helper")
    child = world.child(parent, agent=helper)
    qid = ask(world, child, needs_person=True)["message_id"]
    context = world.messages.question_context(world.tenant, child, "q1")
    assert context == {
        "message_id": qid, "reason": "needs_person", "task": "the task",
        "child_run_id": child, "child_agent_id": helper, "child_agent_name": "Research helper",
        "parent_run_id": parent, "parent_agent_id": boss, "parent_agent_name": "Boss",
    }
    assert world.messages.question_context(world.tenant, child, "another") is None
    assert world.messages.question_context("t_other", child, "q1") is None


# ------------------------------------------------------------------------------- a turn id that is already used


def test_a_follow_up_turn_is_not_taken_from_another_run(world):
    parent = world.parent()
    child = world.child(parent, status="completed")
    message = world.send(parent, child)["message_id"]
    taken = uuid.UUID(follow_up_turn_run_id(message))
    world.runs.create_run(world.tenant, uuid.uuid4(), 1, "something else", taken)

    assert world.reopen(child) == "undeliverable"

    (stored,) = world.messages.history(world.tenant, child)
    assert (stored["state"], stored["reason"]) == ("undeliverable", "derived_run_mismatch")
    assert stored["delivered_run_id"] is None and world.run(child)["conversation_id"] is None


def test_a_parent_is_not_woken_into_another_run(world):
    conversation, boss = world.conversation()
    parent = world.parent(conversation=conversation, agent=boss)
    child = world.child(parent)
    question = ask(world, child)["message_id"]
    world.finish(parent)
    taken = uuid.UUID(follow_up_turn_run_id(question))
    world.runs.create_run(world.tenant, uuid.uuid4(), 1, "something else", taken)

    result = world.messages.wake_parent(
        world.tenant, conversation, message=question, refusal=None, roles=("editor",), max_turns_per_hour=30
    )

    assert result == {"outcome": "escalated", "wake": [child]}
    (escalated,) = world.of_type(child, "agent_question_escalated")
    assert escalated["reason"] == "derived_run_mismatch"
    assert [t["id"] for t in world.runs.list_turns(world.tenant, conversation)] == [parent]
