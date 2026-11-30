"""Two worker processes with different executor ids on one DBOS system schema: a run of the one that
stops heartbeating is completed by the other, once; a live one keeps its runs."""

from __future__ import annotations

import os
import signal
import uuid

import pytest
from dbos import DBOSClient
from sqlalchemy import create_engine, text

from worker_tests.conftest import (
    APP_DB_URL,
    DBOS_DB_URL,
    drop_schema,
    enqueue_run,
    event_rows,
    new_schema,
    ticket_spec,
    wait_for,
    wait_terminal,
)
from worker_tests.test_crash_recovery import APP_VERSION, WorkerProcess, _env
from worker_tests.workflow_run_helpers import (
    cleanup_definitions,
    enqueue_workflow_run,
    publish_workflow,
    wait_event,
)

STALE_SECONDS = 6.0
FAST = {
    "EAP_EXECUTOR_HEARTBEAT_SECONDS": "0.5",
    "EAP_EXECUTOR_STALE_SECONDS": str(STALE_SECONDS),
    "EAP_EXECUTOR_SWEEP_SECONDS": "0.5",
}


class Pool:
    """The worker processes of one test and the DBOS system schema they share."""

    def __init__(self, tmp_path) -> None:
        self.schema = new_schema("eap_test_takeover")
        self.tmp_path = tmp_path
        self.procs: list[WorkerProcess] = []
        self.client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=self.schema)
        suffix = uuid.uuid4().hex[:8]
        self.a, self.b = f"worker-a-{suffix}", f"worker-b-{suffix}"

    def start(self, executor_id: str, name: str, **extra: str) -> WorkerProcess:
        proc = WorkerProcess(_env(self.schema, executor_id, **FAST, **extra), self.tmp_path / f"{name}.log")
        self.procs.append(proc)
        proc.wait_ready()
        return proc

    def dbos_row(self, run_id) -> tuple[str, str, int]:
        """(status, executor_id, recovery_attempts) of the run's DBOS workflow."""
        engine = create_engine(DBOS_DB_URL.replace("postgresql://", "postgresql+psycopg://", 1))
        try:
            with engine.connect() as conn:
                return tuple(conn.execute(
                    text(
                        f'SELECT status, executor_id, recovery_attempts FROM "{self.schema}".workflow_status'
                        " WHERE workflow_uuid = :i"
                    ),
                    {"i": str(run_id)},
                ).one())
        finally:
            engine.dispose()

    def close(self) -> None:
        for proc in self.procs:
            if proc.proc.poll() is None:
                proc.proc.send_signal(signal.SIGCONT)  # a stopped process cannot handle SIGKILL's wait
            proc.kill()
        self.client.destroy()
        drop_schema(self.schema)


@pytest.fixture
def pool(worker, tmp_path):
    pool = Pool(tmp_path)
    try:
        yield pool
    finally:
        pool.close()
        with worker.engine.begin() as conn:
            conn.execute(text("DELETE FROM worker_executors WHERE system_schema = :s"), {"s": pool.schema})


@pytest.fixture
def defs(worker, tenant):
    yield
    cleanup_definitions(worker.engine, tenant)


def _log(proc: WorkerProcess) -> str:
    return proc.log_path.read_text()


def _nap(seconds: int) -> dict:
    return {
        "name": "Nap",
        "input_schema": {"type": "object"},
        "start": "nap",
        "steps": [
            {"id": "nap", "type": "sleep", "duration": f"PT{seconds}S", "next": "after"},
            {"id": "after", "type": "tool", "tool_id": "clock.now", "input": {}},
        ],
    }


NAP_KEYS = [
    "start", "step:nap:started", "step:nap:sleeping", "step:nap:completed",
    "step:after:started", "step:after:completed", "end",
]


def _start_nap(worker, pool, tenant, seconds: int):
    workflow_id, version_id = publish_workflow(worker.engine, tenant, _nap(seconds))
    return enqueue_workflow_run(
        pool.client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id, version_id=version_id,
        input_value={}, app_version=APP_VERSION,
    )


def test_a_dead_workers_run_is_completed_once_by_another_worker(worker, tenant, pool):
    first = pool.start(pool.a, "a", EAP_CRASH_AT="after_tool_call")
    run_id = enqueue_run(
        pool.client, worker.run_store, tenant_id=tenant, spec=ticket_spec(), input_text="Laptop will not boot",
        app_version=APP_VERSION,
    )
    # Worker A dies mid-run, right after the external call: its heartbeat stops with it.
    assert first.wait_exit() == 137, _log(first)
    assert pool.dbos_row(run_id)[:2] == ("PENDING", pool.a)

    second = pool.start(pool.b, "b")
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
    assert run["status"] == "completed", (run["error"], _log(second))
    assert f"took over 1 pending workflow(s) of executor {pool.a}" in _log(second)
    wait_for(lambda: pool.dbos_row(run_id)[0] == "SUCCESS", what="the DBOS workflow to finish")
    assert pool.dbos_row(run_id) == ("SUCCESS", pool.b, 2)

    assert worker.tickets.ticket_count(tenant, f"{run_id}:") == 1
    assert worker.tickets.call_count(tenant, f"{run_id}:") == 2  # at least once; the service deduplicates
    events = event_rows(worker.engine, run_id)
    keys = [e[1] for e in events]
    assert len(keys) == len(set(keys)) and keys[-1] == "end"
    assert [e[2] for e in events].count("run_completed") == 1

    # The old pod comes back under the same executor id: nothing is left for it, nothing runs again.
    returned = pool.start(pool.a, "a-returned")
    assert "No workflows to recover" in _log(returned)
    assert event_rows(worker.engine, run_id) == events
    assert worker.tickets.call_count(tenant, f"{run_id}:") == 2
    assert pool.dbos_row(run_id) == ("SUCCESS", pool.b, 2)


def _start_pair(worker, pool, tenant, seconds: int):
    """Two ready workers and a run asleep on one of them: (run id, its owner, the other, the owner's id)."""
    procs = {pool.a: pool.start(pool.a, "a"), pool.b: pool.start(pool.b, "b")}
    run_id = _start_nap(worker, pool, tenant, seconds)
    wait_event(worker.engine, run_id, "step:nap:sleeping")
    owner_id = pool.dbos_row(run_id)[1]
    other_id = pool.b if owner_id == pool.a else pool.a
    return run_id, procs[owner_id], procs[other_id], owner_id, other_id


def test_a_frozen_worker_that_resumes_does_not_run_the_work_again(worker, tenant, pool, defs):
    """A worker stops heartbeating while its process survives (a hung node, a paused VM). The other
    takes the run over; when the first resumes, DBOS's ownership token stops its stale execution."""
    run_id, owner, other, owner_id, other_id = _start_pair(worker, pool, tenant, 20)
    owner.proc.send_signal(signal.SIGSTOP)
    try:
        run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
    finally:
        owner.proc.send_signal(signal.SIGCONT)
    assert run["status"] == "completed", (run["error"], _log(other))
    assert f"took over 1 pending workflow(s) of executor {owner_id}" in _log(other)

    wait_for(lambda: "no longer owned by this execution" in _log(owner), timeout=60,
             what="the stale execution of the resumed worker to be refused")
    assert [e[1] for e in event_rows(worker.engine, run_id)] == NAP_KEYS
    wait_for(lambda: pool.dbos_row(run_id)[0] == "SUCCESS", what="the DBOS workflow to finish")
    assert pool.dbos_row(run_id) == ("SUCCESS", other_id, 2)


def test_a_live_worker_is_not_taken_over(worker, tenant, pool, defs):
    # Busy with one run for several thresholds, while the other worker sweeps throughout.
    run_id, owner, other, owner_id, _ = _start_pair(worker, pool, tenant, int(STALE_SECONDS * 4))
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
    assert run["status"] == "completed", run["error"]
    wait_for(lambda: pool.dbos_row(run_id)[0] == "SUCCESS", what="the DBOS workflow to finish")
    assert pool.dbos_row(run_id) == ("SUCCESS", owner_id, 1)
    assert "took over" not in _log(owner) + _log(other)
    assert [e[1] for e in event_rows(worker.engine, run_id)] == NAP_KEYS
