"""A background child's end reaches its parent (docs/agents/communication.md, "done and escalation"): the parent
conversation is woken once through the child's run subscription; a running parent without one reads a notice at its
next safe point.

In-process worker; the API in a thread answers the permission check of every delivery."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest
from eap_db.testing import delete_tenant_rows

from eap_run_store import RunSubscriptionStore
from eap_schemas.run_subscriptions import child_subscription_id, subscription_turn_run_id

# Imported at collection, so the workflows are registered before the session worker launches DBOS.
from eap_worker.run_subscriptions import run_subscriptions
from worker_tests.conftest import APP_VERSION, enqueue_run, wait_for
from worker_tests.subscription_api import api  # noqa: F401 - fixture
from worker_tests.test_agent_messages import (
    _LOOP,
    ANN,
    GATED_TASK,
    Team,
    Waiting,
    _cleanup,
    steps,
    tick,
)
from worker_tests.test_tool_approval import TICKET_ARGS
from worker_tests.workflow_run_helpers import agent_spec, publish_agent, publish_workflow

ROUTINE = {
    "name": "Digest", "input_schema": {"type": "object"},
    "start": "now", "steps": [{"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}],
}


def deliver() -> dict:
    """One run subscription tick."""
    return asyncio.run_coroutine_threadsafe(run_subscriptions(datetime.now(timezone.utc), {}), _LOOP).result(60)


def notice_of(turn: dict) -> dict:
    return json.loads(turn["input"].split("<run_event>\n", 1)[1].rsplit("\n</run_event>", 1)[0])


class Chat:
    """A conversation with the supervisor whose first turn started one background child."""

    def __init__(self, team: Team, task: str = steps(), *, spec: dict[str, Any] | None = None,
                 call: tuple[str, dict[str, Any]] | None = None) -> None:
        self.team = team
        store = team.worker.run_store
        spec = spec or team.boss_spec
        agent_id = team.boss_id if spec is team.boss_spec else publish_agent(team.worker.engine, team.tenant, spec)
        self.conversation_id = store.create_conversation(team.tenant, agent_id)[0]["id"]
        run_id = uuid.uuid4()
        text_ = steps(call or ("helper", {"input": task}))
        store.create_turn(team.tenant, self.conversation_id, 1, text_, run_id, actor=ANN)
        enqueue_run(
            team.client, store, tenant_id=team.tenant, spec=spec, input_text=text_, app_version=APP_VERSION,
            run_id=run_id, agent_id=uuid.UUID(agent_id), create_row=False,
        )
        self.parent = str(run_id)
        assert team.finished(self.parent)["status"] == "completed"
        (self.child,) = team.children(self.parent)

    def turns(self) -> list[dict]:
        return self.team.worker.run_store.list_turns(self.team.tenant, self.conversation_id)

    def woken(self, source: str) -> dict:
        """The turn that told the parent conversation about `source`'s end."""
        turn_id = str(subscription_turn_run_id(child_subscription_id(self.child), source))
        wait_for(lambda: deliver() is not None and any(t["id"] == turn_id for t in self.turns()),
                 timeout=60, interval=0.5, what="the parent's turn")
        return self.team.finished(turn_id)


@pytest.fixture
def team(worker, client, tenant, api):
    yield Team(worker, client, tenant)
    with worker.engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "run_subscription_deliveries", "run_subscriptions")
    _cleanup(worker, tenant)


def test_a_finished_child_wakes_the_parent_conversation_once_with_its_result(worker, tenant, team):
    chat = Chat(team)
    team.finished(chat.child)
    turn = chat.woken(chat.child)
    deliver()
    deliver()
    assert turn["status"] == "completed", turn["error"]
    event = notice_of(turn)
    assert event["source"]["kind"] == "child_agent" and event["source"]["run_id"] == chat.child
    assert event["source"]["name"] == "Helper" and event["status"] == "completed" and "Saw:" in json.dumps(event)
    assert "A run you started in the background has ended" in turn["input"]
    assert [t["id"] for t in chat.turns()] == [chat.parent, turn["id"]]
    (sent,) = [e for e in team.events(chat.child, "agent_message_sent")]
    (received,) = team.events(turn["id"], "agent_message_received")
    assert sent["kind"] == received["kind"] == "notice" and sent["message_id"] == received["message_id"]
    assert team.events(chat.child, "subscription_delivery")[0]["turn_run_id"] == turn["id"]


def test_a_failed_child_escalates_with_its_status_and_error(worker, client, tenant, api):
    team = Team(worker, client, tenant, helper={"model": {"provider": "test", "name": "fail-400"}})
    try:
        chat = Chat(team)
        assert team.finished(chat.child)["status"] == "failed"
        event = notice_of(chat.woken(chat.child))
        assert event["status"] == "failed" and event["source"]["run_status"] == "failed"
        assert event["outcome"] is None and event["error"]["code"]
    finally:
        with worker.engine.begin() as conn:
            delete_tenant_rows(conn, tenant, "run_subscription_deliveries", "run_subscriptions")
        _cleanup(worker, tenant)


def test_a_child_a_person_stopped_is_reported_cancelled(worker, client, tenant, team):
    chat = Chat(team, GATED_TASK)
    client.cancel_workflow(chat.child, cancel_children=True)
    worker.run_store.cancel_run_tree(tenant, uuid.UUID(chat.child))
    assert notice_of(chat.woken(chat.child))["status"] == "cancelled"


def test_a_child_cancelled_with_its_parent_wakes_nobody(worker, client, tenant, team):
    conversation = worker.run_store.create_conversation(tenant, team.boss_id)[0]["id"]
    run_id = uuid.uuid4()
    text_ = steps(("helper", {"input": GATED_TASK}), ("tickets__create", TICKET_ARGS))
    worker.run_store.create_turn(tenant, conversation, 1, text_, run_id, actor=ANN)
    enqueue_run(
        client, worker.run_store, tenant_id=tenant, spec=team.boss_spec, input_text=text_, app_version=APP_VERSION,
        run_id=run_id, agent_id=uuid.UUID(team.boss_id), create_row=False,
    )
    wait_for(lambda: team.children(str(run_id)), what="the child")
    (child,) = team.children(str(run_id))
    wait_for(lambda: team.events(str(run_id), "tool_approval_waiting"), what="the parent to wait")
    client.cancel_workflow(str(run_id), cancel_children=True)
    worker.run_store.cancel_run_tree(tenant, run_id)
    deliver()
    assert [t["id"] for t in worker.run_store.list_turns(tenant, conversation)] == [str(run_id)]
    (delivery,) = RunSubscriptionStore(worker.engine).deliveries(tenant, source_run_id=child)
    assert (delivery["state"], delivery["reason"]) == ("skipped", "parent_cancelled")


def test_a_reopened_child_reports_again(worker, tenant, team):
    chat = Chat(team)
    team.finished(chat.child)
    first = chat.woken(chat.child)
    team.send(chat.parent, chat.child, "once more")
    tick()
    wait_for(lambda: len(team.turns(chat.child)) == 2, what="the follow-up turn")
    follow_up = team.turns(chat.child)[1]["id"]
    team.finished(follow_up)
    second = chat.woken(follow_up)
    assert second["id"] != first["id"] and "once more" in notice_of(second)["outcome"]


def test_a_background_workflow_child_wakes_the_parent_conversation(worker, client, tenant, team):
    workflow_id, _ = publish_workflow(worker.engine, tenant, ROUTINE)
    spec = {**agent_spec("orchestrator", name="Runner"),
            "workflow_tools": [{"workflow_id": workflow_id, "name": "digest", "mode": "background"}]}
    chat = Chat(team, spec=spec, call=("digest", {}))
    team.finished(chat.child)
    event = notice_of(chat.woken(chat.child))
    assert event["source"]["kind"] == "child_workflow" and event["source"]["name"] == "Digest"
    assert event["status"] == "completed"


def test_a_running_parent_without_a_conversation_reads_the_notice_at_its_next_safe_point(worker, tenant, team):
    held = Waiting(team, steps())  # the parent is inside its own gated tool call
    team.finished(held.child)
    tick()
    tick()
    team.approve(held.parent)
    parent = team.finished(held.parent)
    assert parent["status"] == "completed", parent["error"]
    (received,) = team.events(held.parent, "agent_message_received")
    assert received["kind"] == "notice" and '"status":"completed"' in received["body"]
    assert [e["kind"] for e in team.events(held.child, "agent_message_sent")] == ["notice"]


def test_a_child_that_outlives_a_parent_without_a_conversation_reports_to_nobody(worker, tenant, team):
    parent, child = team.start_child(task=steps())
    team.finished(child)
    tick()
    tick()
    (undelivered,) = team.events(child, "agent_message_undelivered")
    assert undelivered["reason"] == "parent_gone"
