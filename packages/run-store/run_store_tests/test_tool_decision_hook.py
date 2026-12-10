"""`EventLog.append_tool_decision(..., in_transaction=hook)`: something that must happen exactly when a decision is
recorded (an operation proposal's claim) happens in the decision's own transaction, under the run-row lock, and only
when this call records the decision."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

TOOL = "tool_approved"


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM pending_approvals WHERE tenant_id = :t"), {"t": tenant_id})
        conn.execute(text("DELETE FROM execution_events WHERE tenant_id = :t"), {"t": tenant_id})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant_id})


def _waiting_run(run_store, event_log, tenant, call="call_1"):
    run_id = uuid4()
    run_store.create_run(tenant, uuid4(), 1, "hi", run_id)
    run_store.set_status(tenant, run_id, "running")
    run_store.heartbeat(tenant, run_id)
    event_log.append_approval_waiting(
        tenant, run_id, "tool", call,
        {"tool_call_id": call, "tool_name": "operations__propose", "args": {},
         "deadline": datetime.now(timezone.utc) + timedelta(hours=1), "workflow_id": str(run_id)},
    )
    return run_id


def _input(engine, run_id):
    with engine.connect() as conn:
        return conn.execute(text("SELECT input FROM runs WHERE id = :r"), {"r": str(run_id)}).scalar_one()


def _decisions(engine, run_id):
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT count(*) FROM execution_events WHERE run_id = :r AND event_key = 'tool:call_1:approval:decision'"),
            {"r": str(run_id)},
        ).scalar_one()


def test_hook_runs_in_the_decisions_transaction(run_store, event_log, engine, tenant):
    run_id = _waiting_run(run_store, event_log, tenant)
    seen = []

    def hook(session):
        # The decision row is already in this transaction, and nobody else can see it or the hook's own write yet.
        seen.append(session.execute(
            text("SELECT count(*) FROM execution_events WHERE run_id = :r AND event_key = 'tool:call_1:approval:decision'"),
            {"r": str(run_id)},
        ).scalar_one())
        session.execute(text("UPDATE runs SET input = 'claimed' WHERE id = :r"), {"r": str(run_id)})
        assert _decisions(engine, run_id) == 0 and _input(engine, run_id) == "hi"

    outcome, event = event_log.append_tool_decision(
        tenant, run_id, "call_1", TOOL, {"decided_by": "alice"}, in_transaction=hook)
    assert (outcome, event.type, seen) == ("created", TOOL, [1])
    assert _decisions(engine, run_id) == 1 and _input(engine, run_id) == "claimed"


def test_a_failing_hook_leaves_no_decision_and_the_call_still_waiting(run_store, event_log, engine, tenant):
    run_id = _waiting_run(run_store, event_log, tenant)

    def hook(session):
        session.execute(text("UPDATE runs SET input = 'claimed' WHERE id = :r"), {"r": str(run_id)})
        raise RuntimeError("the claim failed")

    with pytest.raises(RuntimeError, match="the claim failed"):
        event_log.append_tool_decision(tenant, run_id, "call_1", TOOL, {"decided_by": "alice"}, in_transaction=hook)
    assert _decisions(engine, run_id) == 0 and _input(engine, run_id) == "hi"
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT decided_at FROM pending_approvals WHERE run_id = :r"), {"r": str(run_id)}
        ).scalar_one() is None
    # Nothing was left half done: the same call can still be decided.
    assert event_log.append_tool_decision(tenant, run_id, "call_1", TOOL, {"decided_by": "alice"})[0] == "created"


def test_hook_is_skipped_for_an_existing_decision_and_a_call_that_is_not_waiting(run_store, event_log, engine, tenant):
    run_id = _waiting_run(run_store, event_log, tenant)
    calls = []
    assert event_log.append_tool_decision(tenant, run_id, "call_1", TOOL, {}, in_transaction=calls.append)[0] == "created"
    assert len(calls) == 1
    assert event_log.append_tool_decision(
        tenant, run_id, "call_1", "tool_denied", {}, in_transaction=calls.append)[0] == "exists"
    assert event_log.append_tool_decision(tenant, run_id, "nope", TOOL, {}, in_transaction=calls.append) == ("not_waiting", None)
    assert len(calls) == 1


def test_no_hook_is_the_decision_as_before(run_store, event_log, engine, tenant):
    run_id = _waiting_run(run_store, event_log, tenant)
    assert event_log.append_tool_decision(tenant, run_id, "call_1", TOOL, {})[0] == "created"
