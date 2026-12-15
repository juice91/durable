"""One lock order for every writer that holds a child run's row and its parent's: the parent ("root") first.

Each test stops one writer right after its first run row lock, lets the other run until Postgres shows it waiting on a
lock, then releases the first. Writers that lock the two rows in opposite orders deadlock there, every time.
"""

from __future__ import annotations

import threading
import time
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from eap_run_store import EventLog, RunStore, insert_usage_in_session
from eap_run_store.restore_quiesce import RestoreQuiesceStore

WAIT_SECONDS = 30


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        for table in ("pending_approvals", "run_model_requests", "execution_events"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant_id})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"), {"t": tenant_id})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant_id})


def _child(engine, tenant: str):
    """A running workflow run and its running agent step run."""
    rs = RunStore(engine)
    root, kid = uuid4(), uuid4()
    rs.create_workflow_run(tenant, uuid4(), 1, "{}", root)
    rs.create_child_agent_run(tenant, uuid4(), 1, "hi", kid, root, "step_0")
    rs.mark_running(tenant, root)
    rs.mark_running(tenant, kid)
    return kid


def _cancel(engine, tenant, run_id):
    RunStore(engine).cancel_run_tree(tenant, run_id)


def _finish(engine, tenant, run_id):
    RunStore(engine).finish_with_end(tenant, run_id, "completed", "done")


def _quiesce(engine, tenant, run_id):
    store = RestoreQuiesceStore(engine)
    quiesce_id = store.begin()
    try:
        with Session(engine) as session:
            store._flag_run(session, quiesce_id, tenant, str(run_id))
            session.commit()
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM restore_quiesce WHERE id = :i"), {"i": quiesce_id})


def _append(engine, tenant, run_id):
    EventLog(engine).append(tenant, run_id, "late", "cancel_requested", {})


def _interleave(engine, first, second) -> None:
    """Run `first` up to its first run row lock, then `second` until it waits on a lock, then both to their end."""
    held, resume = threading.Event(), threading.Event()
    pids: dict[str, int] = {}
    errors: list[BaseException] = []

    def after(conn, cursor, statement, parameters, context, executemany):
        name = threading.current_thread().name
        pids[name] = cursor.connection.info.backend_pid
        if name == "first" and not held.is_set() and " FROM runs " in statement and "FOR UPDATE" in statement:
            held.set()
            assert resume.wait(WAIT_SECONDS)

    def before(conn, cursor, statement, parameters, context, executemany):
        pids[threading.current_thread().name] = cursor.connection.info.backend_pid

    def run(work):
        try:
            work()
        except BaseException as exc:  # noqa: BLE001 - reported by the test thread
            errors.append(exc)

    def waiting_on_a_lock(pid: int) -> bool:
        with engine.connect() as conn:
            return conn.execute(
                text("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :p"), {"p": pid}
            ).scalar_one_or_none() is True

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)
    one = threading.Thread(target=run, args=(first,), name="first")
    two = threading.Thread(target=run, args=(second,), name="second")
    try:
        one.start()
        assert held.wait(WAIT_SECONDS), errors
        two.start()
        deadline = time.monotonic() + WAIT_SECONDS
        while not ("second" in pids and waiting_on_a_lock(pids["second"])):
            assert two.is_alive() and time.monotonic() < deadline, ("the second writer never waited", errors)
            time.sleep(0.01)
    finally:
        resume.set()
        for thread in (one, two):
            if thread.ident is not None:
                thread.join(WAIT_SECONDS)
        event.remove(engine, "before_cursor_execute", before)
        event.remove(engine, "after_cursor_execute", after)
    assert not one.is_alive() and not two.is_alive()
    assert errors == []


@pytest.mark.parametrize("closer", [_cancel, _finish, _quiesce], ids=["cancel", "finish", "quiesce"])
@pytest.mark.parametrize("closer_first", [True, False], ids=["closer_first", "append_first"])
def test_ending_a_child_run_never_deadlocks_with_an_append(engine, tenant, closer, closer_first):
    kid = _child(engine, tenant)
    writers = [lambda: closer(engine, tenant, kid), lambda: _append(engine, tenant, kid)]
    _interleave(engine, *(writers if closer_first else writers[::-1]))
    assert EventLog(engine).get_event(tenant, kid, "end") is not None


def _usage(key: str) -> dict:
    return {
        "request_key": key, "model_id": "test:model", "provider_model_name": "model", "input_tokens": 1,
        "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "usage_measured": True,
        "cost_usd": None, "price_source": None,
    }


def test_usage_rows_on_an_ended_child_run_never_deadlock_with_an_append(engine, tenant):
    # A writer that holds only the child's row (the worker's model request usage) must not reach for the parent's:
    # Postgres takes a KEY SHARE on it, through the foreign key, when one transaction updates the child twice.
    kid = _child(engine, tenant)
    _finish(engine, tenant, kid)

    def write_usage():
        with Session(engine) as session:
            session.execute(text("SELECT id FROM runs WHERE tenant_id = :t AND id = :r FOR UPDATE"),
                            {"t": tenant, "r": str(kid)})
            insert_usage_in_session(session, tenant, kid, [_usage("model:0"), _usage("model:0:failed:0")])
            session.commit()

    _interleave(engine, write_usage, lambda: _append(engine, tenant, kid))
    assert RunStore(engine).get_run(tenant, kid)["input_tokens"] == 2
