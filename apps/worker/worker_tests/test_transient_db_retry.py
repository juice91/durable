"""A transient database error in a persistence step is retried (eap_worker.db_retry): the run completes.

The fault is injected at the store call a step makes, once per (call, key), on the in-process worker. `after`
faults raise once the real call has committed (a lost acknowledgement), so the retry also proves that a second
execution writes nothing twice.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import psycopg
import pytest
from dbos import DBOS
from sqlalchemy.exc import OperationalError

import eap_worker.spans_step as spans_step
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, wait_terminal
from worker_tests.test_tool_approval import (
    decide as decide_tool,
    gated_spec,
    prompt,
    side_effects,
    wait_waiting,
)
from worker_tests.tool_run_helpers import enqueue_tool_run
from worker_tests.workflow_run_helpers import (
    agent_spec,
    cleanup_definitions,
    decide,
    demo_spec,
    enqueue_workflow_run,
    publish_agent,
    publish_workflow,
    wait_event,
)


def transient() -> OperationalError:
    return OperationalError(
        "SELECT 1", {}, psycopg.OperationalError("server closed the connection unexpectedly")
    )


class Faults:
    def __init__(self, monkeypatch) -> None:
        self.monkeypatch = monkeypatch
        self.raised: list[tuple[str, Any]] = []

    def once(self, target: Any, name: str, *, key=lambda args: args[1], when: str = "after", only=None) -> None:
        """Make `target.name` raise a transient error the first time it is called with each `key(args)` that
        `only(args)` accepts: before the real call, or after it."""
        real = getattr(target, name)
        seen: set[Any] = set()

        def faulty(*args: Any, **kwargs: Any) -> Any:
            if only is not None and not only(args):
                return real(*args, **kwargs)
            k = str(key(args))
            if k in seen:
                return real(*args, **kwargs)
            seen.add(k)
            if when == "after":
                real(*args, **kwargs)
            self.raised.append((name, k))
            raise transient()

        self.monkeypatch.setattr(target, name, faulty)

    def names(self) -> set[str]:
        return {name for name, _ in self.raised}


@pytest.fixture
def faults(monkeypatch) -> Faults:
    return Faults(monkeypatch)


@pytest.fixture
def defs(worker, tenant):
    yield
    cleanup_definitions(worker.engine, tenant)


def _steps(workflow_id: str) -> list[str]:
    return [s["function_name"] for s in DBOS.list_workflow_steps(workflow_id)]


def _contiguous_once(worker, run_id) -> list[str]:
    rows = event_rows(worker.engine, run_id)
    assert [r[0] for r in rows] == list(range(len(rows)))
    keys = [r[1] for r in rows]
    assert len(set(keys)) == len(keys) and keys.count("end") == 1
    return keys


def _of(tenant: str):
    return lambda args: bool(args) and args[0] == tenant


def test_agent_run_survives_a_lost_write_in_every_persistence_step(worker, client, tenant, faults):
    mine = _of(tenant)
    faults.once(worker.run_store, "mark_running", only=mine)  # eap.start_run
    faults.once(worker.event_log, "append", key=lambda a: a[2], only=mine)  # eap.append_event, every key
    faults.once(worker.event_log, "append_approval_waiting", key=lambda a: a[3], only=mine)  # tool_approval_begin
    faults.once(worker.event_log, "get_event", key=lambda a: a[2], when="before",
                only=lambda a: a[0] == tenant and str(a[2]).endswith(":decision"))  # tool_approval_decisions
    faults.once(worker.run_store, "recorded_cost_usd", when="before", only=mine)  # eap.check_budget
    faults.once(worker.run_store, "set_status", only=mine)  # eap.finish_run
    faults.once(spans_step, "_materialise", key=lambda a: a[2], when="before", only=lambda a: a[1] == tenant)

    spec = gated_spec(limits={"max_cost_usd": "100"})
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec, input_text=prompt(),
                         app_version=APP_VERSION)
    call_id = wait_waiting(worker, run_id)[0]["tool_call_id"]
    assert decide_tool(worker, client, tenant, run_id, call_id) == "created"
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)

    assert run["status"] == "completed", run["error"]
    assert client.retrieve_workflow(str(run_id)).get_result()["status"] == "completed"
    assert faults.names() >= {
        "mark_running", "append", "append_approval_waiting", "get_event", "recorded_cost_usd", "set_status",
        "_materialise",
    }, faults.raised
    _contiguous_once(worker, run_id)
    assert [state for _, state in side_effects(worker, tenant)] == ["completed"]
    assert worker.tickets.call_count(tenant, f"{run_id}:") == 1  # the tool itself was never repeated
    assert _steps(str(run_id)).count("eap.finish_run") == 1  # one recorded result however many attempts


def test_a_conversation_turn_survives_a_lost_history_read(worker, client, tenant, faults):
    conversation, _ = worker.run_store.create_conversation(tenant, uuid.uuid4())
    faults.once(worker.run_store, "completed_turns_before", when="before", only=_of(tenant))  # eap.load_history
    run_id, _ = worker.run_store.create_turn(tenant, conversation["id"], 1, "hi", uuid.uuid4())
    enqueue_run(client, worker.run_store, tenant_id=tenant, spec=agent_spec(), input_text="hi",
                app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(conversation["agent_id"]),
                create_row=False)
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
    assert run["status"] == "completed", run["error"]
    assert faults.names() == {"completed_turns_before"}


def test_workflow_run_survives_a_lost_write_in_every_persistence_step(worker, client, tenant, defs, faults):
    agent_id = publish_agent(worker.engine, tenant, agent_spec())
    workflow_id, version_id = publish_workflow(worker.engine, tenant, demo_spec(agent_id))
    mine = _of(tenant)
    faults.once(worker.run_store, "mark_running", only=mine)  # eap.start_workflow_run, and the child's eap.start_run
    faults.once(worker.event_log, "append", key=lambda a: (a[1], a[2]), only=mine)  # step_begin and append_event
    faults.once(worker.run_store, "create_child_agent_run", key=lambda a: a[4], only=mine)  # resolve_agent
    faults.once(worker.event_log, "append_approval_waiting", key=lambda a: a[3], only=mine)  # approval_begin
    faults.once(worker.event_log, "get_event", key=lambda a: a[2], when="before",
                only=lambda a: a[0] == tenant and str(a[2]) == "step:approve:decision")  # approval_decision
    faults.once(worker.run_store, "set_status", key=lambda a: a[1], only=mine)  # eap.finish_run

    run_id = enqueue_workflow_run(
        client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id, version_id=version_id,
        input_value={"q": "urgent: disk"}, app_version=APP_VERSION,
    )
    wait_event(worker.engine, run_id, "step:approve:waiting", timeout=90)
    assert decide(worker.event_log, client, tenant_id=tenant, run_id=run_id, step_id="approve") == "created"
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)

    assert run["status"] == "completed", run["error"]
    assert faults.names() >= {
        "mark_running", "append", "create_child_agent_run", "append_approval_waiting", "get_event", "set_status",
    }, faults.raised
    keys = _contiguous_once(worker, run_id)
    assert "step:approve:completed" in keys and "step:done:completed" in keys


def test_tool_run_survives_a_lost_start_write(worker, client, tenant, faults):
    faults.once(worker.run_store, "mark_running", only=_of(tenant))  # eap.start_tool_run
    run_id = uuid.uuid4()
    enqueue_tool_run(
        client, worker.run_store, tenant_id=tenant, tool_id="tickets.create",
        args={"title": "x", "body": "y"}, app_version=APP_VERSION, run_id=run_id,
    )
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
    assert run["status"] == "completed", run["error"]
    assert faults.names() == {"mark_running"}
    assert worker.tickets.call_count(tenant, f"{run_id}:") == 1


def test_a_permanent_database_error_is_not_retried(worker, client, tenant, monkeypatch):
    calls: list[str] = []
    real = worker.run_store.mark_running

    def broken(tenant_id, run_id, *args, **kwargs):
        if tenant_id != tenant:
            return real(tenant_id, run_id, *args, **kwargs)
        calls.append(str(run_id))
        raise OperationalError("SELECT 1", {}, psycopg.errors.DiskFull("could not extend file"))

    monkeypatch.setattr(worker.run_store, "mark_running", broken)
    run_id = uuid.uuid4()
    enqueue_tool_run(
        client, worker.run_store, tenant_id=tenant, tool_id="tickets.create",
        args={"title": "x", "body": "y"}, app_version=APP_VERSION, run_id=run_id,
    )
    from worker_tests.conftest import wait_for

    wait_for(lambda: client.retrieve_workflow(str(run_id)).get_status().status == "ERROR", timeout=60,
             what="the workflow to end ERROR")
    assert calls == [str(run_id)]
    assert json.loads(worker.run_store.get_run(tenant, run_id)["input"])  # the row is still there, unfinished
