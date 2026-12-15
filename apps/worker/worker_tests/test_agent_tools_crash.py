"""Agents as tools survive a worker kill: while the child runs, and after it finished but before the
caller recorded the tool result. Recovery resumes both workflows; the child is never started twice.
Real subprocesses, always stopped in `finally`."""

from __future__ import annotations

import json
import uuid

import pytest
from dbos import DBOSClient

from worker_tests.conftest import DBOS_DB_URL, enqueue_run, event_rows, wait_for, wait_terminal
from worker_tests.lost_answer_server import CLOSE, LostServer
from worker_tests.test_agent_tools import ask, children, supervisor_spec
from worker_tests.test_tool_approval import decide, wait_waiting
from worker_tests.test_crash_recovery import APP_VERSION, WorkerProcess, _env, crash_schema  # noqa: F401 - fixture
from worker_tests.workflow_run_helpers import agent_spec, cleanup_definitions, publish_agent, publish_workflow


@pytest.fixture
def defs(worker, tenant):
    yield
    cleanup_definitions(worker.engine, tenant)


@pytest.mark.parametrize(
    "crash_at, child_model, child_tools",
    [
        ("after_agent_tool_start", "echo", ()),  # killed right after the child workflow was started
        ("after_agent_tool_result", "ticket", ("tickets.create",)),  # child done, caller has recorded nothing
    ],
)
def test_a_kill_around_an_agent_tool_call_recovers_with_one_child_run(
    worker, tenant, defs, crash_schema, tmp_path, crash_at, child_model, child_tools
):
    executor_id = f"at-crash-{uuid.uuid4().hex[:8]}"
    child_id = publish_agent(worker.engine, tenant, agent_spec(child_model, tools=child_tools, name="Helper"))
    spec = supervisor_spec({"agent_id": child_id, "name": "helper"})
    client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
    procs: list[WorkerProcess] = []
    try:
        extra = {"EAP_CRASH_AT": crash_at, "EAP_CRASH_MARKER": str(tmp_path / "marker")}
        first = WorkerProcess(_env(crash_schema, executor_id, **extra), tmp_path / "worker1.log")
        procs.append(first)
        first.wait_ready()
        run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec,
                             input_text=ask(("helper", "please help")), app_version=APP_VERSION)
        assert first.wait_exit() == 137, (tmp_path / "worker1.log").read_text()
        assert worker.run_store.get_run(tenant, run_id)["status"] == "running"

        recovering = WorkerProcess(_env(crash_schema, executor_id), tmp_path / "worker2.log")
        procs.append(recovering)
        row = wait_terminal(worker.run_store, tenant, run_id, timeout=120)
        assert row["status"] == "completed", (row["error"], (tmp_path / "worker2.log").read_text()[-3000:])
        kids = children(worker.engine, run_id)
        assert len(kids) == 1 and kids[0]["status"] == "completed"
        assert row["output"].startswith("Supervisor: ok: ") and kids[0]["id"] in row["output"]

        events = event_rows(worker.engine, run_id)
        seqs = [e[0] for e in events]
        assert seqs == list(range(seqs[0], seqs[0] + len(seqs))), seqs
        keys = [e[1] for e in events]
        assert len(set(keys)) == len(keys)  # one event per key
        call_id = kids[0]["parent_step_id"]
        assert keys.count(f"agent_tool:{call_id}:started") == 1
        assert keys.count(f"agent_tool:{call_id}:completed") == 1
        assert keys.count(f"tool:{call_id}:result") == 1
        assert sum(1 for e in events if e[2] == "run_completed") == 1
        child_events = event_rows(worker.engine, kids[0]["id"])
        assert [e[2] for e in child_events].count("run_completed") == 1
        if child_tools:
            assert worker.tickets.ticket_count(tenant, f"{kids[0]['id']}:") == 1  # the child's tool ran once
    finally:
        for proc in procs:
            proc.kill()
        client.destroy()


@pytest.mark.parametrize("kind", ["agent", "workflow"])
def test_a_kill_after_a_child_with_an_unknown_outcome_ended_recovers_to_the_same_end(
    worker, tenant, defs, crash_schema, tmp_path, kind
):
    executor_id = f"at-crash-{uuid.uuid4().hex[:8]}"
    client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
    procs: list[WorkerProcess] = []
    with LostServer(CLOSE) as server:
        send = {"method": "POST", "url": server.url("lost")}
        if kind == "agent":
            child = publish_agent(
                worker.engine, tenant, agent_spec("mcp", tools=("http.request_unsafe",), name="Poster")
            )
            spec = supervisor_spec({"agent_id": child, "name": "post"})
            text = json.dumps({"tool": "http__request_unsafe", "args": send})
        else:
            step = {"id": "post", "type": "tool", "tool_id": "http.request_unsafe", "input": send}
            child = publish_workflow(worker.engine, tenant, {
                "name": "Post", "input_schema": {"type": "object"}, "start": "post", "steps": [step]})[0]
            spec = supervisor_spec()
            del spec["agent_tools"]
            spec["workflow_tools"] = [{"workflow_id": child, "name": "post"}]
            text = "go"
        try:
            env = {"EAP_HTTP_UNSAFE_ALLOW_HOSTS": "127.0.0.1"}
            crash = {"EAP_CRASH_AT": f"after_{kind}_tool_result", "EAP_CRASH_MARKER": str(tmp_path / "marker")}
            first = WorkerProcess(_env(crash_schema, executor_id, **env, **crash), tmp_path / "worker1.log")
            procs.append(first)
            first.wait_ready()
            run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec,
                                 input_text=ask(("post", text), ("post", text)), app_version=APP_VERSION)
            if kind == "agent":  # an agent's unsafe call waits for a person
                (kid,) = wait_for(lambda: children(worker.engine, run_id), timeout=60, what="the child")
                (waiting,) = wait_waiting(worker, uuid.UUID(kid["id"]))
                decide(worker, client, tenant, uuid.UUID(kid["id"]), waiting["tool_call_id"])
            assert first.wait_exit() == 137, (tmp_path / "worker1.log").read_text()
            assert worker.run_store.get_run(tenant, run_id)["status"] == "running"

            recovering = WorkerProcess(_env(crash_schema, executor_id, **env), tmp_path / "worker2.log")
            procs.append(recovering)
            row = wait_terminal(worker.run_store, tenant, run_id, timeout=120)
            assert row["status"] == "needs_attention", (row, (tmp_path / "worker2.log").read_text()[-3000:])
            (kid,) = children(worker.engine, run_id)
            assert kid["status"] == "needs_attention" and kid["id"] in row["error"]
            assert server.requests == [("POST", "/lost")]
            keys = [e[1] for e in event_rows(worker.engine, run_id)]
            assert len(set(keys)) == len(keys) and keys.count("end") == 1
        finally:
            for proc in procs:
                proc.kill()
            client.destroy()
