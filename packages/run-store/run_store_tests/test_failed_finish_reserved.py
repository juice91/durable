"""A run that ends in failure while one of its side effects is still `reserved` ends `needs_attention`.

One rule (settle_failed_end_in_session) in one place: the workers' own failed end, finish_with_end, the cancel and the
stranded sweep all reach it through the event append, so they agree."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_db.testing import delete_tenant_rows
from eap_run_store import END_EVENT_KEY, PostgresSideEffectStore

QUIET = timedelta(minutes=5)
ERROR = "ToolError: the downstream service is unavailable"


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        delete_tenant_rows(conn, tenant_id, "audit_log", "execution_events", "side_effects")
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"), {"t": tenant_id})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant_id})


def _run(run_store, tenant):
    run_id = uuid4()
    run_store.create_run(tenant, uuid4(), 1, "hi", run_id)
    run_store.mark_running(tenant, run_id)
    return run_id


def _end(event_log, tenant, run_id):
    return next(e for e in event_log.list_events(tenant, run_id) if e.type == "run_failed")


def _worker_failure(run_store, event_log, tenant, run_id) -> None:
    """What a worker does when a run fails: its own `end`, then the status."""
    event_log.append(tenant, run_id, END_EVENT_KEY, "run_failed", {"status": "failed", "error": ERROR, "error_code": "tool_error"})
    run_store.set_status(tenant, run_id, "failed", None, ERROR)


def test_a_failed_run_with_a_reserved_side_effect_needs_attention(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    PostgresSideEffectStore(engine, tenant).reserve(f"{run_id}:m0:call_1")
    _worker_failure(run_store, event_log, tenant, run_id)

    run = run_store.get_run(tenant, run_id)
    assert run["status"] == "needs_attention"
    assert run["error"] == ERROR  # the error is kept
    end = _end(event_log, tenant, run_id)
    assert end.data["status"] == "needs_attention"
    assert end.data["error"] == ERROR
    assert end.data["unknown_side_effect"] == f"{run_id}:m0:call_1"


def test_finish_with_end_needs_attention_too(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    PostgresSideEffectStore(engine, tenant).reserve(f"{run_id}:tool")
    assert run_store.finish_with_end(tenant, run_id, "failed", None, ERROR) is True
    assert run_store.get_run(tenant, run_id)["status"] == "needs_attention"
    assert _end(event_log, tenant, run_id).data["unknown_side_effect"] == f"{run_id}:tool"


def test_a_failed_run_whose_side_effects_completed_stays_failed(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    ledger = PostgresSideEffectStore(engine, tenant)
    ledger.reserve(f"{run_id}:m0:call_1")
    ledger.complete(f"{run_id}:m0:call_1", {"ok": True})
    _worker_failure(run_store, event_log, tenant, run_id)

    assert run_store.get_run(tenant, run_id)["status"] == "failed"
    assert "unknown_side_effect" not in _end(event_log, tenant, run_id).data


def test_a_failed_run_without_side_effects_stays_failed(run_store, event_log, tenant):
    run_id = _run(run_store, tenant)
    _worker_failure(run_store, event_log, tenant, run_id)
    assert run_store.get_run(tenant, run_id)["status"] == "failed"
    assert "unknown_side_effect" not in _end(event_log, tenant, run_id).data


def test_another_runs_reserved_row_does_not_count(run_store, event_log, engine, tenant):
    run_id, other = _run(run_store, tenant), _run(run_store, tenant)
    PostgresSideEffectStore(engine, tenant).reserve(f"{other}:tool")
    _worker_failure(run_store, event_log, tenant, run_id)
    assert run_store.get_run(tenant, run_id)["status"] == "failed"


def test_a_completed_run_is_not_touched_by_a_reserved_row(run_store, engine, tenant):
    run_id = _run(run_store, tenant)
    PostgresSideEffectStore(engine, tenant).reserve(f"{run_id}:tool")
    run_store.finish_with_end(tenant, run_id, "completed", "ok")
    assert run_store.get_run(tenant, run_id)["status"] == "completed"


def test_the_normal_finish_and_the_stranded_sweep_agree(run_store, event_log, engine, tenant):
    """Same ledger state, same status and the same unknown side effect, whichever path ends the run."""
    for reserved in (True, False):
        normal, stranded = _run(run_store, tenant), _run(run_store, tenant)
        for run_id in (normal, stranded):
            if reserved:
                PostgresSideEffectStore(engine, tenant).reserve(f"{run_id}:tool")
        _worker_failure(run_store, event_log, tenant, normal)
        with engine.begin() as conn:
            conn.execute(text("UPDATE runs SET updated_at = now() - interval '1 hour' WHERE id = :r"), {"r": str(stranded)})
        swept = run_store.finish_stranded(tenant, stranded, quiet_for=QUIET, reason="ERROR")

        expected = "needs_attention" if reserved else "failed"
        assert run_store.get_run(tenant, normal)["status"] == swept == expected
        for run_id in (normal, stranded):
            assert ("unknown_side_effect" in _end(event_log, tenant, run_id).data) is reserved
