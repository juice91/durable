"""PostgresSideEffectStore.reserve and the run it reserves for: no new key once the run has ended or a cancel was
requested, decided under the run's row lock."""

from __future__ import annotations

import threading
import time
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_run_store import CANCEL_EVENT_KEY, PostgresSideEffectStore, RunCancelled
from eap_run_store import store as store_module
from eap_run_store.store import END_EVENT_KEY, _lock_run, append_event_in_session
from run_store_tests.test_failed_finish_reserved import _run, tenant  # noqa: F401 - fixture


def _store(engine, tenant_id, run_id):
    return PostgresSideEffectStore(engine, tenant_id, run_id=run_id)


def _cancel(event_log, tenant_id, run_id):
    event_log.append(tenant_id, run_id, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "alice"})


def _child(run_store, tenant_id, parent):
    run_id = uuid4()
    run_store.create_child_agent_run(
        tenant_id, uuid4(), 1, "hi", run_id, parent_run_id=parent, parent_step_id="s"
    )
    return run_id


def _keys(engine, tenant_id):
    with engine.connect() as conn:
        found = conn.execute(text("SELECT key FROM side_effects WHERE tenant_id = :t ORDER BY key"), {"t": tenant_id})
        return [r.key for r in found]


def _refused(store, key) -> str:
    with pytest.raises(RunCancelled) as raised:
        store.reserve(key)
    return raised.value.reason


def _wait_for_a_lock_waiter(engine, thread) -> None:
    """Until a session of this database waits for a row lock: the other side of the race is blocked."""
    deadline = time.monotonic() + 30
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        while time.monotonic() < deadline:
            assert thread.is_alive(), "finished without waiting for the run's lock"
            if conn.execute(text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )).scalar_one():
                return
            time.sleep(0.02)
    raise AssertionError("nothing waited for the run's lock")


def test_a_cancel_requested_refuses_a_new_key(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    _cancel(event_log, tenant, run_id)
    assert _refused(_store(engine, tenant, run_id), f"{run_id}:a") == "cancel"
    assert _keys(engine, tenant) == []


def test_an_ended_run_refuses_a_new_key_and_still_answers_old_ones(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    ledger = _store(engine, tenant, run_id)
    assert ledger.reserve(f"{run_id}:done") == ("new", None)
    ledger.complete(f"{run_id}:done", {"value": 1})
    assert ledger.reserve(f"{run_id}:open") == ("new", None)
    event_log.append(tenant, run_id, END_EVENT_KEY, "run_completed", {"output": "ok"})

    assert ledger.reserve(f"{run_id}:done") == ("completed", {"value": 1})  # a replay needs it
    assert ledger.reserve(f"{run_id}:open") == ("reserved", None)
    assert _refused(ledger, f"{run_id}:next") == "end"
    assert _keys(engine, tenant) == [f"{run_id}:done", f"{run_id}:open"]


def test_an_ancestors_cancel_refuses_its_descendants_but_its_end_alone_does_not(run_store, event_log, engine, tenant):
    root = _run(run_store, tenant)
    child = _child(run_store, tenant, root)
    grandchild = _child(run_store, tenant, child)
    assert _store(engine, tenant, grandchild).reserve(f"{grandchild}:before") == ("new", None)
    _cancel(event_log, tenant, root)
    for run_id in (child, grandchild):
        assert _refused(_store(engine, tenant, run_id), f"{run_id}:after") == "cancel"

    done = _run(run_store, tenant)
    background = _child(run_store, tenant, done)
    event_log.append(tenant, done, END_EVENT_KEY, "run_completed", {"output": "ok"})
    assert _store(engine, tenant, background).reserve(f"{background}:a") == ("new", None)


def test_a_key_of_no_run_is_reserved_without_the_check(engine, tenant):
    assert _store(engine, tenant, None).reserve("maintenance:1") == ("new", None)


def test_another_tenants_run_neither_stops_nor_is_touched(run_store, event_log, engine, tenant):
    run_id = _run(run_store, tenant)
    other = f"other_{tenant}"
    try:
        assert _store(engine, other, run_id).reserve(f"{run_id}:a") == ("new", None)
        assert _keys(engine, tenant) == []
        _cancel(event_log, tenant, run_id)
        # The cancel is the first tenant's: the other tenant has no such run, so nothing of it stops.
        assert _store(engine, other, run_id).reserve(f"{run_id}:b") == ("new", None)
        assert _refused(_store(engine, tenant, run_id), f"{run_id}:a") == "cancel"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM side_effects WHERE tenant_id = :t"), {"t": other})


def test_cancel_holding_the_lock_first_means_no_reservation(run_store, engine, tenant):
    run_id = _run(run_store, tenant)
    outcome: list = []

    def reserve():
        try:
            outcome.append(_store(engine, tenant, run_id).reserve(f"{run_id}:a"))
        except RunCancelled as exc:
            outcome.append(exc.reason)

    thread = threading.Thread(target=reserve)
    with run_store.Session() as session:
        _lock_run(session, tenant, run_id)
        append_event_in_session(session, tenant, run_id, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "a"})
        thread.start()
        _wait_for_a_lock_waiter(engine, thread)
        session.commit()
    thread.join(timeout=30)
    assert outcome == ["cancel"] and _keys(engine, tenant) == []


def test_a_reservation_holding_the_lock_first_is_seen_by_the_cancel(run_store, event_log, engine, tenant, monkeypatch):
    run_id = _run(run_store, tenant)
    locked, release = threading.Event(), threading.Event()
    check = store_module._refuse_stopped_run

    def paused(session, tenant_id, rid):
        check(session, tenant_id, rid)  # the run's row is locked and nothing stops it
        locked.set()
        assert release.wait(30)

    monkeypatch.setattr(store_module, "_refuse_stopped_run", paused)
    outcome: list = []
    reserver = threading.Thread(target=lambda: outcome.append(_store(engine, tenant, run_id).reserve(f"{run_id}:a")))
    reserver.start()
    assert locked.wait(30)

    def cancel():
        _cancel(event_log, tenant, run_id)
        outcome.append(run_store.cancel_run_tree(tenant, run_id).status)

    canceller = threading.Thread(target=cancel)
    canceller.start()
    _wait_for_a_lock_waiter(engine, canceller)
    release.set()
    reserver.join(timeout=30)
    canceller.join(timeout=30)
    assert outcome == [("new", None), "needs_attention"]
