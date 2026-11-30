"""The display-only `sleeping` status: a running run with an open `sleep` step (its `step_sleeping` event has no
completion and its wake-up is ahead), with the earliest wake-up time as `wake_at`."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        for table in ("pending_approvals", "execution_events", "runs"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant_id})


def _in(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def _run(run_store, tenant):
    run_id = uuid4()
    run_store.create_workflow_run(tenant, uuid4(), 1, "{}", run_id)
    run_store.set_status(tenant, run_id, "running")
    run_store.heartbeat(tenant, run_id)
    return run_id


def _sleeping(event_log, tenant, run_id, wake_at, key="step:wait:sleeping"):
    event_log.append(tenant, run_id, key, "step_sleeping", {"step_id": "wait", "wake_at": wake_at})


def _read(run_store, tenant, run_id):
    return run_store.get_run(tenant, run_id)


def _listed(run_store, tenant, status):
    return {r["id"] for r in run_store.list_runs(tenant, status=[status])}


def test_a_sleeping_run_shows_sleeping_and_its_wake_up_time(run_store, event_log, tenant):
    run_id = _run(run_store, tenant)
    assert _read(run_store, tenant, run_id)["wake_at"] is None
    wake = _in(3600)
    _sleeping(event_log, tenant, run_id, wake)
    run = _read(run_store, tenant, run_id)
    assert run["status"] == "running" and run["display_status"] == "sleeping"
    assert run["wake_at"] == datetime.fromisoformat(wake)


@pytest.mark.parametrize(("phase", "kind"), [("completed", "step_completed"), ("failed", "step_failed")])
def test_the_step_ending_ends_the_sleep(run_store, event_log, tenant, phase, kind):
    run_id = _run(run_store, tenant)
    _sleeping(event_log, tenant, run_id, _in(3600))
    event_log.append(tenant, run_id, f"step:wait:{phase}", kind, {"step_id": "wait"})
    run = _read(run_store, tenant, run_id)
    assert run["display_status"] == "running" and run["wake_at"] is None


def test_the_earliest_open_wake_up_wins_and_scoped_keys_close_only_their_own(run_store, event_log, tenant):
    run_id = _run(run_store, tenant)
    early, late = _in(600), _in(7200)
    _sleeping(event_log, tenant, run_id, late, "loop:each.0:step:wait:sleeping")
    _sleeping(event_log, tenant, run_id, early, "loop:each.1:step:wait:sleeping")
    assert _read(run_store, tenant, run_id)["wake_at"] == datetime.fromisoformat(early)
    event_log.append(tenant, run_id, "loop:each.1:step:wait:completed", "step_completed", {"step_id": "wait"})
    run = _read(run_store, tenant, run_id)
    assert run["display_status"] == "sleeping" and run["wake_at"] == datetime.fromisoformat(late)


def test_a_wake_up_in_the_past_is_not_sleeping(run_store, event_log, tenant):
    run_id = _run(run_store, tenant)
    _sleeping(event_log, tenant, run_id, _in(-5))
    run = _read(run_store, tenant, run_id)
    assert run["display_status"] == "running" and run["wake_at"] is None


def test_an_ended_run_is_not_sleeping(run_store, event_log, tenant):
    run_id = _run(run_store, tenant)
    _sleeping(event_log, tenant, run_id, _in(3600))
    run_store.cancel_run_tree(tenant, run_id)
    run = _read(run_store, tenant, run_id)
    assert run["display_status"] == "failed" and run["wake_at"] is None


def test_recovering_and_waiting_approval_come_first(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    _sleeping(event_log, tenant, run_id, _in(3600))
    event_log.append_approval_waiting(
        tenant, run_id, "step", "ok",
        {"step_id": "ok", "prompt": "?", "timeout_hours": 1, "workflow_id": str(run_id), "deadline": _in(3600)},
    )
    assert _read(run_store, tenant, run_id)["display_status"] == "waiting_approval"
    with engine.begin() as conn:
        conn.execute(text("UPDATE runs SET heartbeat_at = now() - interval '1 minute' WHERE id = :r"), {"r": str(run_id)})
    assert _read(run_store, tenant, run_id)["display_status"] == "recovering"


def test_the_list_filters_by_sleeping(run_store, event_log, tenant):
    asleep, awake = _run(run_store, tenant), _run(run_store, tenant)
    _sleeping(event_log, tenant, asleep, _in(3600))
    assert _listed(run_store, tenant, "sleeping") == {str(asleep)}
    assert {str(asleep), str(awake)} <= _listed(run_store, tenant, "running")
