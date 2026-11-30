"""Workflows as tools survive a worker kill: right after the child workflow was started, and after it finished but
before the caller recorded the tool result. Recovery resumes both workflows; the child is never started twice and its
side effect runs once. Real subprocesses, always stopped in `finally`."""

from __future__ import annotations

import uuid

import pytest
from dbos import DBOSClient

from worker_tests.conftest import DBOS_DB_URL, enqueue_run, event_rows, wait_terminal
from worker_tests.test_agent_tools import ask
from worker_tests.test_crash_recovery import APP_VERSION, WorkerProcess, _env, crash_schema  # noqa: F401 - fixture
from worker_tests.test_workflow_tools import agent, kids
from worker_tests.workflow_run_helpers import cleanup_definitions, publish_workflow


@pytest.fixture
def defs(worker, tenant):
    yield
    cleanup_definitions(worker.engine, tenant)


def ticket_workflow() -> dict:
    """One side effect: a ticket whose key is under the child run id."""
    schema = {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"]}
    step = {"id": "open", "type": "tool", "tool_id": "tickets.create",
            "input": {"title": {"$ref": "input.input"}, "body": "From an agent."}}
    return {"name": "Open Ticket", "input_schema": schema, "start": "open", "steps": [step]}


@pytest.mark.parametrize("crash_at", ["after_workflow_tool_start", "after_workflow_tool_result"])
def test_a_kill_around_a_workflow_tool_call_recovers_with_one_child_run(
    worker, tenant, defs, crash_schema, tmp_path, crash_at
):
    executor_id = f"wt-crash-{uuid.uuid4().hex[:8]}"
    workflow_id, _ = publish_workflow(worker.engine, tenant, ticket_workflow())
    spec = agent({"workflow_id": workflow_id, "name": "open_ticket"})
    client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
    procs: list[WorkerProcess] = []
    try:
        extra = {"EAP_CRASH_AT": crash_at, "EAP_CRASH_MARKER": str(tmp_path / "marker")}
        first = WorkerProcess(_env(crash_schema, executor_id, **extra), tmp_path / "worker1.log")
        procs.append(first)
        first.wait_ready()
        run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec,
                             input_text=ask(("open_ticket", "disk full")), app_version=APP_VERSION)
        assert first.wait_exit() == 137, (tmp_path / "worker1.log").read_text()
        assert worker.run_store.get_run(tenant, run_id)["status"] == "running"

        recovering = WorkerProcess(_env(crash_schema, executor_id), tmp_path / "worker2.log")
        procs.append(recovering)
        row = wait_terminal(worker.run_store, tenant, run_id, timeout=120)
        assert row["status"] == "completed", (row["error"], (tmp_path / "worker2.log").read_text()[-3000:])
        children = kids(worker, tenant, run_id)
        assert len(children) == 1 and children[0]["status"] == "completed"
        assert children[0]["id"] in row["output"]
        events = event_rows(worker.engine, run_id)
        keys = [e[1] for e in events]
        assert len(set(keys)) == len(keys)
        call_id = children[0]["parent_step_id"]
        assert keys.count(f"workflow_tool:{call_id}:started") == 1
        assert keys.count(f"workflow_tool:{call_id}:completed") == 1
        assert keys.count(f"tool:{call_id}:result") == 1
        assert [e[2] for e in event_rows(worker.engine, uuid.UUID(children[0]["id"]))].count("run_completed") == 1
        assert worker.tickets.ticket_count(tenant, f"{children[0]['id']}:") == 1
    finally:
        for proc in procs:
            proc.kill()
        client.destroy()
