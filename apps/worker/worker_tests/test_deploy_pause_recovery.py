"""A pause-and-resume deploy (deploy/scripts/up.sh with an unchanged workflow layout): the worker is stopped
gracefully while a run is in flight, runs are queued while no worker runs, and the next worker (same executor id and
application version) finishes both. The workflow-run counterparts are in test_workflow_sigterm_recovery.py."""

from __future__ import annotations

import uuid

from dbos import DBOSClient

from worker_tests.conftest import DBOS_DB_URL, enqueue_run, event_rows, ticket_spec, wait_for, wait_terminal
from worker_tests.test_conversation import step_names
from worker_tests.test_crash_recovery import APP_VERSION, WorkerProcess, _env, crash_schema  # noqa: F401 - fixture
from worker_tests.test_tool_approval import gated_spec, side_effects
from worker_tests.test_tool_approval_crash import PROMPT, _approve, _waiting_call


def test_runs_in_flight_and_queued_during_a_pause_complete_on_the_next_worker(
    worker, tenant, crash_schema, tmp_path
):
    executor_id = f"pause-{uuid.uuid4().hex[:8]}"
    store = worker.run_store
    client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
    procs: list[WorkerProcess] = []
    try:
        old = WorkerProcess(_env(crash_schema, executor_id), tmp_path / "old.log")
        procs.append(old)
        old.wait_ready()
        in_flight = enqueue_run(client, store, tenant_id=tenant, spec=gated_spec(), input_text=PROMPT,
                                app_version=APP_VERSION)
        call_id = _waiting_call(worker, in_flight)
        wait_for(lambda: "DBOS.sleep" in step_names(crash_schema, in_flight) or None, timeout=60,
                 what="the wait's recv")

        old.stop()  # SIGTERM, as scaling the StatefulSet to 0 does
        assert old.proc.returncode == 0, (tmp_path / "old.log").read_text()
        assert store.get_run(tenant, in_flight)["status"] == "running"
        recorded = step_names(crash_schema, in_flight)

        # The API is still up: it takes a decision and a new run while there is no worker.
        _approve(worker, client, tenant, in_flight, call_id)
        queued = enqueue_run(client, store, tenant_id=tenant, spec=ticket_spec(),
                             input_text="Laptop will not boot", app_version=APP_VERSION)
        assert store.get_run(tenant, queued)["status"] == "queued"

        new = WorkerProcess(_env(crash_schema, executor_id), tmp_path / "new.log")
        procs.append(new)
        for run_id in (in_flight, queued):
            run = wait_terminal(store, tenant, run_id, timeout=90)
            assert run["status"] == "completed", (run["error"], (tmp_path / "new.log").read_text())
        log = (tmp_path / "new.log").read_text()
        assert "Recovering 1 workflows" in log and "DBOSUnexpectedStepError" not in log
        # What was recorded before the pause was replayed, not repeated: the same operations, plus what came after.
        # (The wait's DBOS.recv is recorded once the decision arrives, before the sleep it already recorded.)
        final = iter(step_names(crash_schema, in_flight))
        assert all(name in final for name in recorded), (recorded, step_names(crash_schema, in_flight))
        assert step_names(crash_schema, in_flight).count("eap.start_run") == 1
        for run_id in (in_flight, queued):
            keys = [e[1] for e in event_rows(worker.engine, run_id)]
            assert len(keys) == len(set(keys)) and keys[-1] == "end", keys
            assert worker.tickets.ticket_count(tenant, f"{run_id}:") == 1
            assert worker.tickets.call_count(tenant, f"{run_id}:") == 1  # each tool ran once
        assert [state for _key, state in side_effects(worker, tenant)] == ["completed", "completed"]
    finally:
        for proc in procs:
            proc.stop()
        client.destroy()
