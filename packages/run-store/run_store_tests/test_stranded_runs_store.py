"""RunStore.find_stranded_candidates and finish_stranded: what the reconciler may finish, and the guards."""

from __future__ import annotations

import threading
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_run_store import CANCEL_EVENT_KEY, END_EVENT_KEY, RUN_STRANDED_CODE, RUN_STRANDED_ERROR

QUIET = timedelta(minutes=5)


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        for table in ("audit_log", "execution_events", "side_effects"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant_id})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"), {"t": tenant_id})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant_id})


def _run(run_store, engine, tenant, *, age_seconds: int = 3600, running: bool = True):
    run_id = uuid4()
    run_store.create_run(tenant, uuid4(), 1, "hi", run_id)
    if running:
        run_store.mark_running(tenant, run_id)
    _age(engine, run_id, age_seconds)
    return run_id


def _age(engine, run_id, seconds: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE runs SET updated_at = now() - make_interval(secs => :s) WHERE id = :r"),
            {"s": seconds, "r": str(run_id)},
        )


def _audit_count(engine, run_id) -> int:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT count(*) FROM audit_log WHERE run_id = :r AND action = 'run.reconcile'"), {"r": str(run_id)}
        ).scalar_one()


def _listed(run_store, tenant) -> set[str]:
    found, after = set(), None
    while page := run_store.find_stranded_candidates(QUIET, 2, after):
        found |= {r["run_id"] for r in page if r["tenant_id"] == tenant}
        after = (page[-1]["created_at"], page[-1]["run_id"])
    return found


def test_candidates_are_the_quiet_unfinished_runs_a_cancel_aside(run_store, event_log, engine, tenant):
    quiet = [_run(run_store, engine, tenant) for _ in range(3)]  # more than one page
    fresh = _run(run_store, engine, tenant, age_seconds=0)
    beating = _run(run_store, engine, tenant)
    run_store.heartbeat(tenant, beating)
    cancelled = _run(run_store, engine, tenant)
    event_log.append(tenant, cancelled, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "ada"})
    done = _run(run_store, engine, tenant)
    run_store.finish_with_end(tenant, done, "completed", "ok")
    _age(engine, done, 3600)

    assert _listed(run_store, tenant) == {str(r) for r in quiet}
    for run_id in (fresh, beating, cancelled, done):
        assert run_store.finish_stranded(tenant, run_id, quiet_for=QUIET, reason="ERROR") is None
        assert _audit_count(engine, run_id) == 0


def test_a_stranded_run_is_failed_once_with_its_end_and_audit(run_store, event_log, engine, tenant):
    run_id = _run(run_store, engine, tenant)
    results: list = []
    threads = [
        threading.Thread(
            target=lambda: results.append(run_store.finish_stranded(tenant, run_id, quiet_for=QUIET, reason="ERROR"))
        )
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results, key=str) == [None, None, None, "failed"]
    run = run_store.get_run(tenant, run_id)
    assert (run["status"], run["error"]) == ("failed", RUN_STRANDED_ERROR)
    assert run["finished_at"] is not None
    end = event_log.get_event(tenant, run_id, END_EVENT_KEY)
    assert end.data == {"status": "failed", "error": RUN_STRANDED_ERROR, "error_code": RUN_STRANDED_CODE}
    assert _audit_count(engine, run_id) == 1


def test_a_reserved_side_effect_needs_attention(run_store, engine, tenant):
    from eap_run_store import PostgresSideEffectStore

    run_id = _run(run_store, engine, tenant)
    PostgresSideEffectStore(engine, tenant).reserve(f"{run_id}:call_1")
    assert run_store.finish_stranded(tenant, run_id, quiet_for=QUIET, reason="ERROR") == "needs_attention"
    assert run_store.get_run(tenant, run_id)["status"] == "needs_attention"


def test_an_end_event_fixes_the_status(run_store, event_log, engine, tenant):
    run_id = _run(run_store, engine, tenant)
    event_log.append(tenant, run_id, END_EVENT_KEY, "run_completed", {"output": "done"})
    _age(engine, run_id, 3600)
    assert run_store.finish_stranded(tenant, run_id, quiet_for=QUIET, reason="ERROR") == "completed"
    assert run_store.get_run(tenant, run_id)["output"] == "done"


def test_another_tenants_run_is_untouched(run_store, engine, tenant):
    run_id = _run(run_store, engine, tenant)
    assert run_store.finish_stranded("someone_else", run_id, quiet_for=QUIET, reason="ERROR") is None
    assert run_store.get_run(tenant, run_id)["status"] == "running"
