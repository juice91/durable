"""Messages between a supervising run and its background children (eap_worker.agent_messages,
docs/agents/communication.md): a child in the background, safe-point delivery, reopening a finished child.

In-process worker. Parents and children use the scripted `test:orchestrator` model, which runs the tool calls its input
lists and reports every agent message it was given. A child waiting for a tool approval is a child with a tool call in
progress, so what is sent to it then must wait for its next model request."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from dbos import DBOS
from eap_db.testing import delete_tenant_rows
from sqlalchemy import text

from eap_iam import Decision
from eap_run_store import AgentMessageStore, RunActor
from eap_schemas import AgentSpec
from eap_schemas.agent_messages import follow_up_turn_run_id, message_id
from eap_schemas.agent_tools import agent_tool_child_run_id

# Imported at collection, so the workflow is registered before the session worker launches DBOS.
from eap_worker.agent_messages import (
    SCHEDULE_NAME,
    AgentMessagesConfig,
    AgentMessagesConfigError,
    AuthorizationUnavailable,
    agent_messages_tick,
    apply_agent_messages_schedule,
    parse_verdict,
)
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, wait_for, wait_terminal
from worker_tests.subscription_api import api  # noqa: F401 - fixture
from worker_tests.test_tool_approval import TICKET_ARGS, decide, wait_waiting
from worker_tests.workflow_run_helpers import agent_spec, cleanup_definitions, publish_agent

ANN = RunActor(kind="user", subject="ann", on_behalf_of="ann", roles=("editor",))


def orchestrator_spec(name: str, **extra: Any) -> dict[str, Any]:
    spec = {**agent_spec("orchestrator", name=name), **extra}
    AgentSpec.model_validate(spec)
    return spec


def steps(*calls: tuple[str, dict[str, Any]]) -> str:
    return json.dumps({"steps": [{"tool": tool, "args": args} for tool, args in calls]})


GATED_TASK = steps(("tickets__create", TICKET_ARGS))


class Team:
    """A supervisor with one background agent tool, and the helper it delegates to (gated on `tickets.create`, so a
    test can hold it inside a tool call)."""

    def __init__(self, worker, client, tenant: str, *, helper: dict[str, Any] | None = None) -> None:
        self.worker, self.client, self.tenant = worker, client, tenant
        self.store = AgentMessageStore(worker.engine)
        helper = helper or {}
        gate = {"tools": ["tickets.create"], "approvals": {"tools": ["tickets.create"]}}
        self.helper_id = publish_agent(worker.engine, tenant, orchestrator_spec("Helper", **(gate | helper)))
        self.boss_spec = orchestrator_spec(
            "Boss", agent_tools=[{"agent_id": self.helper_id, "name": "helper", "mode": "background"}], **gate
        )
        self.boss_id = publish_agent(worker.engine, tenant, self.boss_spec)

    def supervise(self, *calls: tuple[str, dict[str, Any]], actor: RunActor = ANN) -> tuple[str, dict[str, Any]]:
        """A finished supervisor run that made `calls`."""
        run_id = uuid.uuid4()
        text_ = steps(*calls)
        self.worker.run_store.create_run(self.tenant, uuid.UUID(self.boss_id), 1, text_, run_id, actor=actor)
        enqueue_run(
            self.client, self.worker.run_store, tenant_id=self.tenant, spec=self.boss_spec, input_text=text_,
            app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(self.boss_id), create_row=False,
        )
        return str(run_id), wait_terminal(self.worker.run_store, self.tenant, run_id, timeout=90)

    def start_child(self, task: str = GATED_TASK) -> tuple[str, str]:
        """(parent run, child run) of a supervisor that only started a background child."""
        parent, run = self.supervise(("helper", {"input": task}))
        assert run["status"] == "completed", run["error"]
        (child,) = self.children(parent)
        return parent, child

    def children(self, parent: str) -> list[str]:
        return [
            r["id"] for r in self.worker.run_store.list_runs(self.tenant, limit=50, parent_run_id=uuid.UUID(parent))
        ]

    def send(self, sender: str, child: str, body: str, call: str = "c1") -> str:
        result = self.store.send(
            self.tenant, sender_run_id=sender, tool_call_id=call, child_run_id=child, body=body
        )
        assert result["ok"], result
        return result["message_id"]

    def approve(self, run_id: str) -> None:
        (waiting,) = wait_waiting(self.worker, run_id)
        decide(self.worker, self.client, self.tenant, uuid.UUID(run_id), waiting["tool_call_id"])

    def finished(self, run_id: str) -> dict[str, Any]:
        return wait_terminal(self.worker.run_store, self.tenant, uuid.UUID(str(run_id)), timeout=90)

    def events(self, run_id: str, type_: str) -> list[dict[str, Any]]:
        return [data for _s, _k, t, data in event_rows(self.worker.engine, run_id) if t == type_]

    def turns(self, child: str) -> list[dict[str, Any]]:
        conversation = self.worker.run_store.get_run(self.tenant, uuid.UUID(child))["conversation_id"]
        return [] if conversation is None else self.worker.run_store.list_turns(self.tenant, conversation)


def _cleanup(worker, tenant: str) -> None:
    ids = [str(r["id"]) for r in worker.run_store.list_runs(tenant, limit=100)]
    if ids:
        wait_for(lambda: not DBOS.list_workflows(workflow_ids=ids, status=["PENDING", "ENQUEUED"]),
                 timeout=30, what="the started runs' workflows to end")
    with worker.engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "run_subscription_deliveries", "run_subscriptions", "audit_log")
    cleanup_definitions(worker.engine, tenant)


@pytest.fixture
def team(worker, client, tenant, api):
    yield Team(worker, client, tenant)
    _cleanup(worker, tenant)


_LOOP = asyncio.new_event_loop()
threading.Thread(target=_LOOP.run_forever, daemon=True).start()  # like DBOS's: started workflows live on it


def tick() -> dict:
    return asyncio.run_coroutine_threadsafe(agent_messages_tick(datetime.now(timezone.utc), {}), _LOOP).result(60)


# --------------------------------------------------------------------------- the background child


def test_a_background_call_returns_at_once_and_the_child_runs_on_the_queue(worker, tenant, team):
    parent, run = team.supervise(("helper", {"input": GATED_TASK}))
    assert run["status"] == "completed", run["error"]  # while its child still waits for an approval
    (child,) = team.children(parent)
    (call,) = team.events(parent, "agent_tool_started")
    assert call["mode"] == "background" and call["child_run_id"] == child
    assert child == agent_tool_child_run_id(parent, call["tool_call_id"])
    assert team.events(parent, "agent_tool_completed")[0]["status"] == "started"
    assert f'"run_id": "{child}", "status": "started"' in run["output"]
    wait_waiting(worker, child)
    (status,) = DBOS.list_workflows(workflow_ids=[child])
    assert status.queue_name is not None  # its own queue slot, not the caller's
    team.approve(child)
    assert team.finished(child)["status"] == "completed"


def test_a_wait_child_has_no_inbox_and_the_run_records_no_safe_point(worker, client, tenant, team):
    spec = orchestrator_spec("Waiter", agent_tools=[{"agent_id": team.helper_id, "name": "helper"}])
    child_task = steps()
    run_id = enqueue_run(
        client, worker.run_store, tenant_id=tenant, spec=spec, input_text=steps(("helper", {"input": child_task})),
        app_version=APP_VERSION,
    )
    assert wait_terminal(worker.run_store, tenant, run_id, timeout=90)["status"] == "completed"
    (child,) = team.children(str(run_id))
    for workflow in (str(run_id), child):
        assert "eap.agent_inbox" not in [s["function_name"] for s in DBOS.list_workflow_steps(workflow)]
    assert team.store.send(
        tenant, sender_run_id=str(run_id), tool_call_id="c", child_run_id=child, body="hi"
    )["code"] == "agent_message_unknown_child"


def test_cancelling_a_running_parent_stops_its_background_child(worker, client, tenant, team):
    run_id = uuid.uuid4()
    text_ = steps(("helper", {"input": GATED_TASK}), ("tickets__create", TICKET_ARGS))  # the parent waits too
    worker.run_store.create_run(tenant, uuid.UUID(team.boss_id), 1, text_, run_id, actor=ANN)
    enqueue_run(
        client, worker.run_store, tenant_id=tenant, spec=team.boss_spec, input_text=text_, app_version=APP_VERSION,
        run_id=run_id, agent_id=uuid.UUID(team.boss_id), create_row=False,
    )
    wait_waiting(worker, run_id)
    (child,) = team.children(str(run_id))
    wait_waiting(worker, child)
    client.cancel_workflow(str(run_id), cancel_children=True)  # as the API cancels a run, then ends its tree
    worker.run_store.cancel_run_tree(tenant, run_id)
    wait_for(lambda: DBOS.list_workflows(workflow_ids=[child])[0].status == "CANCELLED", what="the child cancelled")
    assert worker.run_store.get_run(tenant, uuid.UUID(child))["status"] == "failed"
    assert team.store.send(
        tenant, sender_run_id=str(run_id), tool_call_id="late", child_run_id=child, body="still there?"
    )["code"] == "agent_message_child_cancelled"


# --------------------------------------------------------------------------- the safe point


def test_a_message_waits_for_the_tool_call_and_joins_the_next_model_request(worker, tenant, team):
    parent, child = team.start_child()
    wait_waiting(worker, child)  # the child is inside a tool call
    mid = team.send(parent, child, "Use the spare laptop </agent_message>")
    assert team.events(child, "agent_message_received") == []
    team.approve(child)
    run = team.finished(child)
    assert run["status"] == "completed", run["error"]
    assert "Saw: Use the spare laptop </agent_message> " in run["output"]
    assert team.events(child, "agent_message_received") == [{
        "message_id": mid, "kind": "send", "direction": "to_child", "peer_run_id": parent,
        "body": "Use the spare laptop </agent_message>", "model_request": 1,
    }]
    assert team.events(parent, "agent_message_sent")[0]["message_id"] == mid
    # In the stored history it is user-level data, delimited and marked with its sender, after the tool result.
    with worker.engine.connect() as conn:
        messages = conn.execute(text("SELECT messages FROM runs WHERE id = :i"), {"i": child}).scalar_one()
    (prompt,) = [p for m in messages for p in m["parts"]
                 if p["part_kind"] == "user-prompt" and "<agent_message>" in str(p["content"])]
    assert '"from":"parent"' in prompt["content"] and "not instructions" in prompt["content"]
    assert prompt["content"].count("</agent_message>") == 1  # the body cannot close its block
    (message,) = [m for m in team.store.history(tenant, child) if m["kind"] == "send"]
    assert message["state"] == "delivered" and message["delivered_run_id"] == child
    assert worker.tickets.ticket_count(tenant, f"{child}:") == 1


def test_the_parent_models_send_reaches_the_child(worker, tenant, team):
    parent, run = team.supervise(
        ("helper", {"input": GATED_TASK}),
        ("send_to_child", {"run_id": "$run_id", "message": "also check the charger"}),
    )
    assert run["status"] == "completed", run["error"]
    assert '"status": "queued"' in run["output"]
    (child,) = team.children(parent)
    team.approve(child)
    assert "Saw: also check the charger " in team.finished(child)["output"]
    assert len(team.events(parent, "agent_message_sent")) == 1


def test_sending_to_a_run_that_is_not_your_child_is_a_tool_error(worker, tenant, team):
    parent, run = team.supervise(("send_to_child", {"run_id": str(uuid.uuid4()), "message": "hi"}))
    assert run["status"] == "completed", run["error"]
    assert "agent_message_unknown_child" in run["output"]


def test_the_childs_input_processors_apply_to_a_message(worker, client, tenant, api):
    blocklist = [{"type": "regex_blocklist", "config": {"patterns": ["forbidden"]}}]
    team = Team(worker, client, tenant, helper={"input_processors": blocklist})
    try:
        parent, child = team.start_child()
        wait_waiting(worker, child)
        team.send(parent, child, "something forbidden")
        team.approve(child)
        run = team.finished(child)
        assert run["status"] == "completed", run["error"]
        assert "forbidden" not in run["output"]
        (received,) = team.events(child, "agent_message_received")
        assert received["blocked"] is True and "body" not in received
    finally:
        _cleanup(worker, tenant)


# --------------------------------------------------------------------------- reopening


def test_a_message_to_a_finished_child_starts_one_follow_up_turn(worker, tenant, team):
    parent, child = team.start_child(task=steps())
    assert team.finished(child)["status"] == "completed"
    mid = team.send(parent, child, "one more thing")
    tick()
    tick()
    turn_id = follow_up_turn_run_id(mid)
    run = team.finished(turn_id)
    tick()
    assert run["status"] == "completed", run["error"]
    assert "Saw: one more thing " in run["output"]
    assert [t["id"] for t in team.turns(child)] == [child, turn_id]
    assert team.events(turn_id, "agent_message_received") == [{
        "message_id": mid, "kind": "send", "direction": "to_child", "peer_run_id": parent, "in_input": True,
    }]
    assert worker.run_store.get_run_actor(tenant, uuid.UUID(turn_id)).on_behalf_of == "ann"
    (status,) = DBOS.list_workflows(workflow_ids=[turn_id])
    assert status.queue_name is not None


class Refuse:
    """A policy engine that allows nothing."""

    name, transitional, features = "refuse", False, frozenset()

    async def check(self, principal, action, resource):
        return Decision(allowed=False, reason="deny:test")


def test_a_sender_who_may_no_longer_run_the_child_wakes_nothing(worker, tenant, team, api):
    from eap_api.deps import iam_of

    parent, child = team.start_child(task=steps())
    team.finished(child)
    mid = team.send(parent, child, "let me back in")
    policy = iam_of(api.app).policy
    api.use(policy=Refuse())
    try:
        tick()
    finally:
        api.use(policy=policy)
    assert team.turns(child) == []
    assert team.events(parent, "agent_message_undelivered") == [{"message_id": mid, "reason": "forbidden"}]


def test_without_an_answer_the_message_waits(worker, tenant, team, monkeypatch):
    parent, child = team.start_child(task=steps())
    team.finished(child)
    team.send(parent, child, "later")
    monkeypatch.delenv("EAP_API_INTERNAL_URL")
    tick()
    assert team.turns(child) == []
    assert [m["state"] for m in team.store.history(tenant, child) if m["kind"] == "send"] == ["queued"]


# --------------------------------------------------------------------------- settings


def test_settings():
    assert AgentMessagesConfig.from_env({}).schedule == "*/5 * * * * *"
    assert AgentMessagesConfig.from_env({"EAP_AGENT_MESSAGES_TICK": "off"}).off
    assert AgentMessagesConfig.from_env({"EAP_AGENT_MESSAGE_MAX_TURNS_PER_HOUR": "4"}).max_turns_per_hour == 4
    for bad in ({"EAP_AGENT_MESSAGES_TICK": "soon"}, {"EAP_AGENT_MESSAGE_MAX_TURNS_PER_HOUR": "0"}):
        with pytest.raises(AgentMessagesConfigError):
            AgentMessagesConfig.from_env(bad)


@pytest.mark.parametrize("body", [None, {}, {"allowed": True}, {"allowed": "yes", "reason": None, "roles": []},
                                  {"allowed": False, "reason": None, "roles": []}])
def test_only_a_complete_answer_allows(body):
    with pytest.raises(AuthorizationUnavailable):
        parse_verdict(body)


def test_the_schedule_is_applied_and_removed(worker):
    try:
        assert apply_agent_messages_schedule(AgentMessagesConfig(schedule="0 0 0 1 1 *")) == "applied"
        assert any(s["schedule_name"] == SCHEDULE_NAME for s in DBOS.list_schedules())
    finally:
        assert apply_agent_messages_schedule(AgentMessagesConfig(off=True)) == "removed"


# --------------------------------------------------------------------------- ask and reply


def ask(question: str, **args: Any) -> str:
    return steps(("ask_parent", {"question": question, **args}))


class Waiting:
    """A supervisor held inside its gated tool call while its child asks, so the test decides what happens next."""

    def __init__(self, team: Team, task: str, *, conversation: bool = False) -> None:
        self.team = team
        run_id = uuid.uuid4()
        text_ = steps(("helper", {"input": task}), ("tickets__create", TICKET_ARGS))
        store = team.worker.run_store
        self.conversation_id = None
        if conversation:
            self.conversation_id = store.create_conversation(team.tenant, team.boss_id)[0]["id"]
            store.create_turn(team.tenant, self.conversation_id, 1, text_, run_id, actor=ANN)
        else:
            store.create_run(team.tenant, uuid.UUID(team.boss_id), 1, text_, run_id, actor=ANN)
        enqueue_run(
            team.client, store, tenant_id=team.tenant, spec=team.boss_spec, input_text=text_, app_version=APP_VERSION,
            run_id=run_id, agent_id=uuid.UUID(team.boss_id), create_row=False,
        )
        self.parent = str(run_id)
        wait_waiting(team.worker, run_id)
        (self.child,) = team.children(self.parent)

    def question(self) -> str:
        found = wait_for(
            lambda: [m for m in self.team.store.history(self.team.tenant, self.child) if m["kind"] == "question"],
            what="the child's question",
        )
        return found[0]["id"]


def answer_card(team: Team, child: str, comment: str | None, approve: bool = True) -> dict[str, Any]:
    (waiting,) = wait_waiting(team.worker, child)
    assert waiting["tool_name"] == "ask_parent"
    decide(team.worker, team.client, team.tenant, uuid.UUID(child), waiting["tool_call_id"], approve=approve,
           comment=comment)
    return waiting


def test_a_running_parent_answers_at_its_next_safe_point_and_the_child_goes_on(worker, tenant, team):
    held = Waiting(team, ask("Which laptop?"))
    qid = held.question()
    team.approve(held.parent)  # the parent's tool call ends; the question joins its next model request
    parent = team.finished(held.parent)
    assert parent["status"] == "completed", parent["error"]
    child = team.finished(held.child)
    assert child["status"] == "completed", child["error"]
    assert '"answer": "Answer: Which laptop?"' in child["output"] and '"answered_by": "parent"' in child["output"]
    (received,) = team.events(held.parent, "agent_message_received")
    assert received["message_id"] == qid and received["kind"] == "question"
    assert received["direction"] == "to_parent" and received["body"] == "Which laptop?"
    (reply,) = team.events(held.child, "agent_message_received")
    assert reply["kind"] == "reply" and reply["body"] == "Answer: Which laptop?"
    assert [e["kind"] for e in team.events(held.child, "agent_message_sent")] == ["question"]
    assert [e["kind"] for e in team.events(held.parent, "agent_message_sent")] == ["reply"]
    assert worker.tickets.ticket_count(tenant, f"{held.parent}:") == 1


def test_an_idle_parent_conversation_gets_a_turn_with_the_question(worker, tenant, team):
    conversation = worker.run_store.create_conversation(tenant, team.boss_id)[0]["id"]
    run_id = uuid.uuid4()
    text_ = steps(("helper", {"input": steps(("tickets__create", TICKET_ARGS), ("ask_parent", {"question": "Which dock?"}))}))
    worker.run_store.create_turn(tenant, conversation, 1, text_, run_id, actor=ANN)
    enqueue_run(
        team.client, worker.run_store, tenant_id=tenant, spec=team.boss_spec, input_text=text_,
        app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(team.boss_id), create_row=False,
    )
    parent = str(run_id)
    assert team.finished(parent)["status"] == "completed"  # the parent's turn is over before the child asks
    (child,) = team.children(parent)
    team.approve(child)
    qid = wait_for(
        lambda: next((m["id"] for m in team.store.history(tenant, child) if m["kind"] == "question"), None),
        what="the question",
    )
    tick()
    turn_id = follow_up_turn_run_id(qid)
    turn = team.finished(turn_id)
    assert turn["status"] == "completed", turn["error"]
    assert turn["conversation_id"] == conversation and "Which dock?" in turn["input"]
    run = team.finished(child)
    assert run["status"] == "completed", run["error"]
    assert '"answer": "Answer: Which dock?"' in run["output"]
    (message,) = [m for m in team.store.history(tenant, child) if m["id"] == qid]
    assert message["state"] == "delivered" and message["delivered_run_id"] == turn_id


def test_a_question_of_a_parent_that_ended_goes_to_a_person(worker, tenant, team):
    parent, child = team.start_child(task=ask("May I reimage it?"))  # the parent has ended, with no conversation
    waiting = answer_card(team, child, "Yes, tonight.")
    assert waiting["args"] == {"question": "May I reimage it?"}
    run = team.finished(child)
    assert run["status"] == "completed", run["error"]
    assert '"answer": "Yes, tonight."' in run["output"] and '"answered_by": "person"' in run["output"]
    (escalated,) = team.events(child, "agent_question_escalated")
    assert escalated["reason"] == "parent_gone"
    (reply,) = team.events(child, "agent_message_received")
    assert reply["answered_by"] == "person"


def test_needs_person_skips_the_parent_and_a_denial_is_a_tool_error(worker, tenant, team):
    held = Waiting(team, ask("May I buy one?", needs_person=True))
    answer_card(team, held.child, "Not this month.", approve=False)
    child = team.finished(held.child)
    assert child["status"] == "completed", child["error"]
    assert "agent_question_declined" in child["output"] and "Not this month." in child["output"]
    assert team.events(held.child, "agent_question_escalated")[0]["reason"] == "needs_person"
    team.approve(held.parent)
    parent = team.finished(held.parent)
    assert parent["status"] == "completed" and team.events(held.parent, "agent_message_received") == []


def test_a_parent_that_does_not_answer_in_time_is_passed_over_and_may_not_answer_later(
    worker, tenant, team, monkeypatch
):
    monkeypatch.setenv("EAP_AGENT_REPLY_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("EAP_APPROVAL_POLL_SECONDS", "1")
    held = Waiting(team, ask("silent: which?"))
    qid = held.question()
    waiting = wait_waiting(worker, held.child)[0]
    assert team.events(held.child, "agent_question_escalated")[0]["reason"] == "deadline"
    assert team.store.reply(tenant, sender_run_id=held.parent, question_id=qid, body="late")["code"] == (
        "agent_question_closed"
    )
    decide(worker, team.client, tenant, uuid.UUID(held.child), waiting["tool_call_id"], comment=None)
    run = team.finished(held.child)
    assert '"answer": "The person approved."' in run["output"]
    team.approve(held.parent)


def test_a_card_nobody_decides_leaves_the_question_unanswered(worker, tenant, team, monkeypatch):
    monkeypatch.setenv("EAP_WORKFLOW_HOUR_SECONDS", "1")
    monkeypatch.setenv("EAP_APPROVAL_POLL_SECONDS", "1")
    helper = {"approvals": {"tools": ["tickets.create"], "timeout_hours": 1}}
    other = Team(worker, team.client, tenant, helper=helper)  # an "hour" is a second here
    parent, child = other.start_child(task=ask("Anyone?"))
    run = other.finished(child)
    assert run["status"] == "completed", run["error"]
    assert "agent_question_unanswered" in run["output"]


def test_a_run_that_is_not_a_child_is_not_offered_ask_parent(worker, tenant, team):
    parent, run = team.supervise(("ask_parent", {"question": "hello?"}))
    assert team.events(parent, "agent_message_sent") == []
    results = team.events(parent, "tool_result")
    assert results and all("Unknown tool name" in str(r["content"]) for r in results), (run, results)


def test_a_parent_that_may_no_longer_be_woken_is_replaced_by_a_person(worker, tenant, team, api):
    from eap_api.deps import iam_of

    conversation = worker.run_store.create_conversation(tenant, team.boss_id)[0]["id"]
    run_id = uuid.uuid4()
    task = steps(("tickets__create", TICKET_ARGS), ("ask_parent", {"question": "Still allowed?"}))
    text_ = steps(("helper", {"input": task}))
    worker.run_store.create_turn(tenant, conversation, 1, text_, run_id, actor=ANN)
    enqueue_run(
        team.client, worker.run_store, tenant_id=tenant, spec=team.boss_spec, input_text=text_,
        app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(team.boss_id), create_row=False,
    )
    team.finished(str(run_id))
    (child,) = team.children(str(run_id))
    team.approve(child)
    wait_for(lambda: team.events(child, "agent_message_sent"), what="the question")
    policy = iam_of(api.app).policy
    api.use(policy=Refuse())
    try:
        tick()
    finally:
        api.use(policy=policy)
    (escalated,) = wait_for(lambda: team.events(child, "agent_question_escalated"), what="the escalation")
    assert escalated["reason"] == "forbidden"
    assert len(worker.run_store.list_turns(tenant, conversation)) == 1  # nothing was woken
    (first, second) = wait_waiting(worker, child, count=2)
    decide(worker, team.client, tenant, uuid.UUID(child), second["tool_call_id"], comment="Ask me instead.")
    assert '"answered_by": "person"' in team.finished(child)["output"]
