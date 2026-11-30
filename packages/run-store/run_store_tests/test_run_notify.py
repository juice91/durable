"""`eap_run_events` notifications: every event append and run status write NOTIFYs inside its own
transaction (delivered on commit, dropped on rollback). The payload names the run, never its data.
"""

from __future__ import annotations

import json
from uuid import uuid4

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from eap_run_store import EventLog, RunStore, append_event_in_session, set_status_in_session
from eap_schemas import RUN_EVENTS_CHANNEL

SECRET = "never-in-a-notification"


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM pending_approvals WHERE tenant_id = :t"), {"t": tenant_id})
        conn.execute(text("DELETE FROM execution_events WHERE tenant_id = :t"), {"t": tenant_id})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"), {"t": tenant_id})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant_id})


class Listener:
    """LISTEN on the run-events channel; `take()` returns what was delivered for one tenant."""

    def __init__(self, engine, tenant: str) -> None:
        self.tenant = tenant
        conninfo = engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
        self.conn = psycopg.connect(conninfo, autocommit=True)
        self.conn.execute(f"LISTEN {RUN_EVENTS_CHANNEL}")

    def take(self) -> list[dict]:
        """Everything delivered so far: a marker sent now arrives after all earlier commits."""
        marker = uuid4().hex
        self.conn.execute("SELECT pg_notify(%s, %s)", (RUN_EVENTS_CHANNEL, marker))
        out = []
        for notify in self.conn.notifies(timeout=10.0):
            if notify.payload == marker:
                return out
            assert len(notify.payload) < 300 and SECRET not in notify.payload
            payload = json.loads(notify.payload)
            if payload["tenant_id"] == self.tenant:
                out.append(payload)
        raise AssertionError("the marker notification never arrived")


@pytest.fixture
def listener(engine, tenant):
    value = Listener(engine, tenant)
    yield value
    value.conn.close()


def _agent_run(rs: RunStore, tenant: str):
    run = uuid4()
    rs.create_run(tenant, uuid4(), 1, SECRET, run)
    return run


def test_an_appended_event_notifies_with_the_run_and_seq_only(engine, tenant, listener):
    rs, log = RunStore(engine), EventLog(engine)
    run = _agent_run(rs, tenant)
    listener.take()

    log.append(tenant, run, "start", "run_started", {"input": SECRET})
    log.append(tenant, run, "model:0:final", "model_message", {"text": SECRET})

    assert listener.take() == [
        {"tenant_id": tenant, "run_id": str(run), "seq": 0},
        {"tenant_id": tenant, "run_id": str(run), "seq": 1},
    ]


def test_a_child_runs_event_names_its_parent(engine, tenant, listener):
    rs, log = RunStore(engine), EventLog(engine)
    root, child = uuid4(), uuid4()
    rs.create_workflow_run(tenant, uuid4(), 1, "{}", root)
    rs.create_child_agent_run(tenant, uuid4(), 1, "hi", child, root, "step_a")
    listener.take()

    log.append(tenant, child, "start", "run_started", {})

    assert listener.take() == [{"tenant_id": tenant, "run_id": str(child), "parent_run_id": str(root), "seq": 0}]


def test_nothing_is_notified_for_a_repeated_key_or_a_rolled_back_append(engine, tenant, listener):
    rs, log = RunStore(engine), EventLog(engine)
    run = _agent_run(rs, tenant)
    log.append(tenant, run, "start", "run_started", {})
    listener.take()

    log.append(tenant, run, "start", "run_started", {})
    with Session(engine) as session:
        append_event_in_session(session, tenant, run, "model:0:final", "model_message", {})
        session.rollback()

    assert listener.take() == []


def test_a_notification_is_delivered_only_when_the_transaction_commits(engine, tenant, listener):
    rs = RunStore(engine)
    run = _agent_run(rs, tenant)
    listener.take()

    with Session(engine) as session:
        append_event_in_session(session, tenant, run, "start", "run_started", {})
        session.flush()
        assert listener.take() == []
        session.commit()

    assert listener.take() == [{"tenant_id": tenant, "run_id": str(run), "seq": 0}]


def _status_note(tenant: str, run) -> dict:
    return {"tenant_id": tenant, "run_id": str(run)}


def test_every_status_write_notifies(engine, tenant, listener):
    rs, log = RunStore(engine), EventLog(engine)
    run = _agent_run(rs, tenant)
    listener.take()

    rs.mark_running(tenant, run)
    assert listener.take() == [_status_note(tenant, run)]

    rs.set_status(tenant, run, "running")
    assert listener.take() == [_status_note(tenant, run)]

    log.append(tenant, run, "end", "run_completed", {"output": "ok"})
    listener.take()
    rs.set_status(tenant, run, "completed", output="ok")
    assert listener.take() == [_status_note(tenant, run)]

    assert rs.set_status(tenant, run, "running") is False  # refused: nothing changed
    assert listener.take() == []


def test_finish_with_end_notifies_the_event_and_the_status(engine, tenant, listener):
    rs = RunStore(engine)
    run = _agent_run(rs, tenant)
    listener.take()

    rs.finish_with_end(tenant, run, "completed", output=SECRET)

    # Postgres folds identical payloads of one transaction; these two differ by `seq`.
    assert listener.take() == [{**_status_note(tenant, run), "seq": 0}, _status_note(tenant, run)]


def test_failed_handoff_and_requeue_notify(engine, tenant, listener):
    rs = RunStore(engine)
    run = _agent_run(rs, tenant)
    listener.take()

    assert rs.mark_enqueue_failed(tenant, run)
    assert listener.take() == [_status_note(tenant, run)]
    assert rs.requeue_after_enqueue_failure(tenant, run)
    assert listener.take() == [_status_note(tenant, run)]
    assert not rs.requeue_after_enqueue_failure(tenant, run)
    assert listener.take() == []


def test_set_status_in_session_notifies_on_commit(engine, tenant, listener):
    rs = RunStore(engine)
    run = _agent_run(rs, tenant)
    listener.take()

    with Session(engine) as session:
        set_status_in_session(session, tenant, run, "running")
        session.commit()

    assert listener.take() == [_status_note(tenant, run)]


def test_an_approval_decision_notifies(engine, tenant, listener):
    rs, log = RunStore(engine), EventLog(engine)
    run = uuid4()
    rs.create_workflow_run(tenant, uuid4(), 1, "{}", run)
    rs.mark_running(tenant, run)
    log.append_approval_waiting(
        tenant, run, "step", "check_gate",
        {"step_id": "check_gate", "prompt": SECRET, "deadline": "2030-01-01T00:00:00+00:00"},
    )
    listener.take()

    assert log.append_step_decision(tenant, run, "check_gate", "step_approved", {"comment": SECRET})[0] == "created"

    assert listener.take() == [{**_status_note(tenant, run), "seq": 1}]


def test_cancel_notifies_the_end_event_and_a_status_set_from_an_existing_end(engine, tenant, listener):
    rs, log = RunStore(engine), EventLog(engine)
    cut_off, running = _agent_run(rs, tenant), _agent_run(rs, tenant)
    log.append(tenant, cut_off, "end", "run_completed", {"output": "ok"})  # no terminal status yet
    listener.take()

    rs.cancel_run_tree(tenant, cut_off)
    assert listener.take() == [_status_note(tenant, cut_off)]

    rs.cancel_run_tree(tenant, running)  # `end` and the status commit together: one notification
    assert listener.take() == [{**_status_note(tenant, running), "seq": 0}]
