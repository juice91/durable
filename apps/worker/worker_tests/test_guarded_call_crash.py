"""A worker that dies between an agent run's `http.request` and the record of its result.

A POST is not sent again: the recovered run ends `needs_attention`. A GET is safe to repeat and the run
completes."""

from __future__ import annotations

import json
import uuid

import pytest
from dbos import DBOSClient

from worker_tests.conftest import DBOS_DB_URL, enqueue_run, ticket_spec, wait_terminal
from worker_tests.test_crash_recovery import APP_VERSION, WorkerProcess, _env, crash_schema  # noqa: F401 - fixture

MODULE = "worker_tests.http_wire_worker"


@pytest.mark.parametrize(
    ("method", "status", "sends"), [("POST", "needs_attention", 1), ("GET", "completed", 2)]
)
def test_an_agent_runs_request_after_a_crash(worker, tenant, crash_schema, tmp_path, method, status, sends):  # noqa: F811
    wire = tmp_path / "wire.log"
    executor_id = f"http-crash-{uuid.uuid4().hex[:8]}"
    env = _env(crash_schema, executor_id, EAP_TEST_WIRE_LOG=str(wire))
    first = WorkerProcess({**env, "EAP_TEST_WIRE_EXIT": "1"}, tmp_path / "w1.log", module=MODULE)
    second: WorkerProcess | None = None
    client: DBOSClient | None = None
    try:
        first.wait_ready()
        client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
        run_id = enqueue_run(
            client, worker.run_store, tenant_id=tenant, app_version=APP_VERSION,
            spec=ticket_spec(tools=("http.request",), model="approval"),
            input_text=json.dumps({"tool": "http__request",
                                   "args": {"method": method, "url": "https://hooks.example.com/x"}}),
        )
        assert first.wait_exit() == 137, (tmp_path / "w1.log").read_text()
        assert wire.read_text().split() == [method]

        second = WorkerProcess(env, tmp_path / "w2.log", module=MODULE)
        run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
        assert run["status"] == status, (run["error"], (tmp_path / "w2.log").read_text())
        assert wire.read_text().split() == [method] * sends
        if status == "needs_attention":
            assert run["error"].startswith("SideEffectOutcomeUnknown:")
    finally:
        first.kill()
        if second is not None:
            second.stop()
        if client is not None:
            client.destroy()
