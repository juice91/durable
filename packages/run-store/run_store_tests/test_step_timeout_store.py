"""Waits with a deadline: the reminder event, the audit row of a decision the platform took, and what the
approvals inbox reads from the events (`on_timeout`, `reminded_at`, whether the run's deadline cut the wait)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_run_store import ApprovalStore, AuditStore, RunNotFound
from eap_run_store.audit import AuditEntry


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        for table in ("pending_approvals", "execution_events", "runs"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant_id})
    # audit_log is append-only: its rows stay with their random tenant.


def _run(run_store, tenant):
    run_id = uuid4()
    run_store.create_workflow_run(tenant, uuid4(), 1, "{}", run_id)
    run_store.set_status(tenant, run_id, "running")
    run_store.heartbeat(tenant, run_id)
    return run_id


def _wait(event_log, tenant, run_id, step_id="gate", **extra):
    deadline = datetime.now(timezone.utc) + timedelta(days=3)
    event_log.append_approval_waiting(
        tenant, run_id, "step", step_id,
        {"step_id": step_id, "prompt": "ok?", "deadline": deadline, "workflow_id": str(run_id), **extra},
    )


def _item(engine, tenant, **kwargs):
    items, _ = ApprovalStore(engine).list(tenant, **kwargs)
    assert len(items) == 1
    return items[0]


def _audit(tenant, run_id):
    return AuditEntry(
        tenant_id=tenant, actor_kind="system", actor_subject="system:timeout", action="approval.timeout",
        outcome="success", resource_kind="workflow", resource_id="w1", run_id=str(run_id),
        detail={"step_id": "gate", "decision": "approved"},
    )


def test_a_reminder_is_written_once_while_the_step_waits(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    _wait(event_log, tenant, run_id)
    assert _item(engine, tenant)["reminded_at"] is None
    data = {"step_id": "gate", "deadline": "2026-12-01T00:00:00+00:00"}
    assert event_log.append_step_reminder(tenant, run_id, "gate", data) is True
    assert event_log.append_step_reminder(tenant, run_id, "gate", {"step_id": "gate", "deadline": "other"}) is False
    event = event_log.get_event(tenant, run_id, "step:gate:reminder")
    assert event.type == "step_reminder" and event.data == data
    assert _item(engine, tenant)["reminded_at"] == event.ts
    assert ApprovalStore(engine).get(tenant, str(run_id), "step", "gate")["reminded_at"] == event.ts


@pytest.mark.parametrize("how", ["decided", "ended", "never_waited"])
def test_no_reminder_once_nobody_is_waited_for(run_store, event_log, engine, tenant, how):
    run_id = _run(run_store, tenant)
    if how != "never_waited":
        _wait(event_log, tenant, run_id)
    if how == "decided":
        event_log.append_step_decision(tenant, run_id, "gate", "step_approved", {"step_id": "gate"})
    if how == "ended":
        event_log.append(tenant, run_id, "end", "run_failed", {})
    assert event_log.append_step_reminder(tenant, run_id, "gate", {"step_id": "gate"}) is False
    assert event_log.get_event(tenant, run_id, "step:gate:reminder") is None


def test_a_reminder_of_another_tenants_run_is_refused(run_store, event_log, tenant):
    run_id = _run(run_store, tenant)
    _wait(event_log, tenant, run_id)
    with pytest.raises(RunNotFound):
        event_log.append_step_reminder("someone_else", run_id, "gate", {"step_id": "gate"})


def test_the_audit_row_is_written_only_by_the_decision_that_won(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    _wait(event_log, tenant, run_id)
    data = {"step_id": "gate", "decided_by": "system:timeout", "timed_out": True}
    first = event_log.append_step_decision(tenant, run_id, "gate", "step_approved", data, audit=_audit(tenant, run_id))
    again = event_log.append_step_decision(tenant, run_id, "gate", "step_approved", data, audit=_audit(tenant, run_id))
    assert (first[0], again[0]) == ("created", "exists")
    rows, _ = AuditStore(engine).list(tenant, action="approval.timeout")
    assert [(r["actor_subject"], r["run_id"], r["detail"]) for r in rows] == [
        ("system:timeout", str(run_id), {"step_id": "gate", "decision": "approved"})
    ]
    item = _item(engine, tenant, status="decided")
    assert item["decision"] == "approved" and item["decided_by"] == "system:timeout"


def test_a_decision_that_lost_writes_no_audit_row(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    _wait(event_log, tenant, run_id)
    event_log.append_step_decision(tenant, run_id, "gate", "step_rejected", {"step_id": "gate", "decided_by": "ann"})
    outcome, event = event_log.append_step_decision(
        tenant, run_id, "gate", "step_approved", {"step_id": "gate"}, audit=_audit(tenant, run_id)
    )
    assert outcome == "exists" and event.data["decided_by"] == "ann"
    assert AuditStore(engine).list(tenant)[0] == []


def test_the_inbox_says_what_happens_at_the_timeout(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    _wait(event_log, tenant, run_id, on_timeout="continue", timeout_next="late", deadline_reason="run")
    item = _item(engine, tenant)
    assert (item["on_timeout"], item["timeout_next"], item["deadline_reason"]) == ("continue", "late", "run")


def test_an_ordinary_wait_has_none_of_the_new_facts(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    _wait(event_log, tenant, run_id, timeout_hours=1)
    item = _item(engine, tenant)
    assert [item[k] for k in ("on_timeout", "timeout_next", "deadline_reason", "reminded_at")] == [None] * 4
