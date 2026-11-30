"""Messages survive a worker kill: after a safe point claimed a message and before its step was recorded, and between a
follow-up turn's commit and its enqueue. Delivered exactly once. Real subprocesses, always stopped in `finally`."""

from __future__ import annotations

import uuid

import pytest
from dbos import DBOSClient

from eap_schemas.agent_messages import follow_up_turn_run_id
from eap_schemas.run_subscriptions import child_subscription_id, subscription_turn_run_id
from worker_tests.conftest import DBOS_DB_URL, enqueue_run, event_rows, wait_terminal
from worker_tests.subscription_api import api  # noqa: F401 - fixture
from worker_tests.test_agent_messages import ANN, GATED_TASK, Team, _cleanup, steps
from worker_tests.test_crash_recovery import APP_VERSION, WorkerProcess, _env, crash_schema  # noqa: F401 - fixture
from worker_tests.test_tool_approval import decide, wait_waiting

TICK = {"EAP_AGENT_MESSAGES_TICK": "* * * * * *"}  # every second, in the subprocess only


@pytest.fixture
def client_(crash_schema):
    client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
    yield client
    client.destroy()


@pytest.fixture
def team(worker, tenant, client_, api):  # the subprocess workers inherit the API's address from the environment
    yield Team(worker, client_, tenant)
    from worker_tests.workflow_run_helpers import cleanup_definitions
    from eap_db.testing import delete_tenant_rows

    with worker.engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "run_subscription_deliveries", "run_subscriptions", "audit_log")
    cleanup_definitions(worker.engine, tenant)


def _parent(team: Team, task: str) -> str:
    run_id = uuid.uuid4()
    text_ = steps(("helper", {"input": task}))
    team.worker.run_store.create_run(team.tenant, uuid.UUID(team.boss_id), 1, text_, run_id, actor=ANN)
    enqueue_run(
        team.client, team.worker.run_store, tenant_id=team.tenant, spec=team.boss_spec, input_text=text_,
        app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(team.boss_id), create_row=False,
    )
    return str(run_id)


def test_a_kill_after_the_safe_point_claimed_still_delivers_the_message_once(
    worker, tenant, team, client_, crash_schema, tmp_path
):
    executor_id = f"msg-crash-{uuid.uuid4().hex[:8]}"
    extra = {
        "EAP_CRASH_AT": "after_agent_inbox_claim", "EAP_CRASH_EVENT_KEY": "inbox:1",
        "EAP_CRASH_MARKER": str(tmp_path / "marker"),
    }
    procs: list[WorkerProcess] = []
    try:
        first = WorkerProcess(_env(crash_schema, executor_id, **extra), tmp_path / "worker1.log")
        procs.append(first)
        first.wait_ready()
        parent = _parent(team, GATED_TASK)
        assert team.finished(parent)["status"] == "completed"
        (child,) = team.children(parent)
        (waiting,) = wait_waiting(worker, child)
        mid = team.send(parent, child, "only once")
        decide(worker, client_, tenant, uuid.UUID(child), waiting["tool_call_id"])
        assert first.wait_exit() == 137, (tmp_path / "worker1.log").read_text()
        (claimed,) = [m for m in team.store.history(tenant, child) if m["kind"] == "send"]
        assert claimed["state"] == "delivered" and claimed["delivered_request"] == 1

        procs.append(WorkerProcess(_env(crash_schema, executor_id), tmp_path / "worker2.log"))
        row = wait_terminal(worker.run_store, tenant, uuid.UUID(child), timeout=120)
        assert row["status"] == "completed", (row["error"], (tmp_path / "worker2.log").read_text()[-3000:])
        assert "Saw: only once " in row["output"] and row["output"].count("only once") == 1
        received = [e for e in event_rows(worker.engine, child) if e[2] == "agent_message_received"]
        assert [e[3]["message_id"] for e in received] == [mid]
        assert worker.tickets.ticket_count(tenant, f"{child}:") == 1
    finally:
        for proc in procs:
            proc.kill()


@pytest.mark.parametrize(
    "crash_at",
    [
        "after_agent_message_turn",  # the turn is committed, the delivery step is not checkpointed
        "before_agent_message_start",  # the step is checkpointed, the turn is not enqueued
    ],
)
def test_a_kill_before_a_follow_up_turn_is_enqueued_starts_it_once(
    worker, tenant, team, crash_schema, tmp_path, crash_at
):
    executor_id = f"msg-crash-{uuid.uuid4().hex[:8]}"
    procs: list[WorkerProcess] = []
    try:
        setup = WorkerProcess(_env(crash_schema, executor_id, EAP_AGENT_MESSAGES_TICK="off"), tmp_path / "worker0.log")
        procs.append(setup)
        setup.wait_ready()
        parent = _parent(team, steps())
        team.finished(parent)
        (child,) = team.children(parent)
        team.finished(child)
        setup.kill()
        mid = team.send(parent, child, "wake up")
        turn_id = follow_up_turn_run_id(mid)

        extra = TICK | {"EAP_CRASH_AT": crash_at, "EAP_CRASH_MARKER": str(tmp_path / "marker")}
        first = WorkerProcess(_env(crash_schema, executor_id, **extra), tmp_path / "worker1.log")
        procs.append(first)
        assert first.wait_exit() == 137, (tmp_path / "worker1.log").read_text()
        assert worker.run_store.get_run(tenant, uuid.UUID(turn_id))["status"] == "queued"

        procs.append(WorkerProcess(_env(crash_schema, executor_id, **TICK), tmp_path / "worker2.log"))
        row = wait_terminal(worker.run_store, tenant, uuid.UUID(turn_id), timeout=120)
        assert row["status"] == "completed", (row["error"], (tmp_path / "worker2.log").read_text()[-3000:])
        assert [t["id"] for t in team.turns(child)] == [child, turn_id]
        types = [e[2] for e in event_rows(worker.engine, turn_id)]
        assert types.count("run_started") == 1 and types.count("agent_message_received") == 1
    finally:
        for proc in procs:
            proc.kill()


def test_a_kill_after_a_question_was_recorded_asks_once_and_the_answer_arrives_once(
    worker, tenant, team, client_, crash_schema, tmp_path
):
    executor_id = f"msg-crash-{uuid.uuid4().hex[:8]}"
    extra = {"EAP_CRASH_AT": "after_agent_question", "EAP_CRASH_MARKER": str(tmp_path / "marker")}
    procs: list[WorkerProcess] = []
    try:
        first = WorkerProcess(_env(crash_schema, executor_id, **extra), tmp_path / "worker1.log")
        procs.append(first)
        first.wait_ready()
        parent = _parent(team, steps(("ask_parent", {"question": "Which one?"})))
        assert first.wait_exit() == 137, (tmp_path / "worker1.log").read_text()

        procs.append(WorkerProcess(_env(crash_schema, executor_id), tmp_path / "worker2.log"))
        team.finished(parent)
        (child,) = team.children(parent)
        (waiting,) = wait_waiting(worker, child, timeout=120)  # the parent is gone: a person answers
        decide(worker, client_, tenant, uuid.UUID(child), waiting["tool_call_id"], comment="The blue one.")
        row = wait_terminal(worker.run_store, tenant, uuid.UUID(child), timeout=120)
        assert row["status"] == "completed", (row["error"], (tmp_path / "worker2.log").read_text()[-3000:])
        assert '"answer": "The blue one."' in row["output"]
        types = [e[2] for e in event_rows(worker.engine, child)]
        for type_ in ("agent_question_escalated", "agent_message_received", "tool_approval_waiting"):
            assert types.count(type_) == 1, (type_, types)
        asked = [e for e in event_rows(worker.engine, child) if e[2] == "agent_message_sent" and e[3]["kind"] == "question"]
        assert len(asked) == 1
        history = [m for m in team.store.history(tenant, child) if m["kind"] != "notice"]
        assert [m["kind"] for m in history] == ["question", "reply"]
    finally:
        for proc in procs:
            proc.kill()


@pytest.mark.parametrize("crash_at", ["after_run_subscription_turn", "before_run_subscription_start"])
def test_a_kill_while_a_childs_end_is_delivered_wakes_the_parent_once(
    worker, tenant, team, client_, crash_schema, tmp_path, crash_at
):
    executor_id = f"msg-crash-{uuid.uuid4().hex[:8]}"
    tick_off = {"EAP_RUN_SUBSCRIPTIONS_TICK": "off"}
    procs: list[WorkerProcess] = []
    try:
        setup = WorkerProcess(_env(crash_schema, executor_id, **tick_off), tmp_path / "worker0.log")
        procs.append(setup)
        setup.wait_ready()
        conversation = worker.run_store.create_conversation(tenant, team.boss_id)[0]["id"]
        run_id = uuid.uuid4()
        text_ = steps(("helper", {"input": steps()}))
        worker.run_store.create_turn(tenant, conversation, 1, text_, run_id, actor=ANN)
        enqueue_run(
            client_, worker.run_store, tenant_id=tenant, spec=team.boss_spec, input_text=text_,
            app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(team.boss_id), create_row=False,
        )
        team.finished(str(run_id))
        (child,) = team.children(str(run_id))
        team.finished(child)
        setup.kill()
        turn_id = subscription_turn_run_id(child_subscription_id(child), child)
        every_second = {"EAP_RUN_SUBSCRIPTIONS_TICK": "* * * * * *"}
        extra = every_second | {"EAP_CRASH_AT": crash_at, "EAP_CRASH_MARKER": str(tmp_path / "marker")}
        first = WorkerProcess(_env(crash_schema, executor_id, **extra), tmp_path / "worker1.log")
        procs.append(first)
        assert first.wait_exit() == 137, (tmp_path / "worker1.log").read_text()

        procs.append(WorkerProcess(_env(crash_schema, executor_id, **every_second), tmp_path / "worker2.log"))
        row = wait_terminal(worker.run_store, tenant, turn_id, timeout=120)
        assert row["status"] == "completed", (row["error"], (tmp_path / "worker2.log").read_text()[-3000:])
        assert [t["id"] for t in worker.run_store.list_turns(tenant, conversation)] == [str(run_id), str(turn_id)]
        types = [e[2] for e in event_rows(worker.engine, turn_id)]
        assert types.count("run_started") == 1 and types.count("agent_message_received") == 1
        assert [e[2] for e in event_rows(worker.engine, child)].count("subscription_delivery") == 1
    finally:
        for proc in procs:
            proc.kill()
