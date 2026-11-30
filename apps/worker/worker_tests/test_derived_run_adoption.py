"""A step or tick that finds a run under its derived id adopts it only when it is the run it would have created."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest

from eap_run_store import is_transient
from eap_schemas.agent_tools import agent_tool_child_run_id
from eap_schemas.workflow_scope import EMPTY_SCOPE, scoped_child_run_id
from eap_schemas.workflow_tools import workflow_tool_child_run_id
from eap_worker.agent_tools import agent_tool_resolve_step
from eap_worker.errors import EVAL_FAILURES, WORKFLOW_FAILURES, EvalRunError
from eap_worker.eval_run import create_children_step, create_workflow_children_step, eval_child_run_id
from eap_worker.workflow_run import resolve_agent_step, resolve_child_step
from eap_worker.workflow_tools import workflow_tool_resolve_step
from worker_tests.conftest import APP_VERSION, event_rows, wait_terminal
from worker_tests.workflow_run_helpers import (
    agent_spec,
    cleanup_definitions,
    enqueue_workflow_run,
    publish_agent,
    publish_workflow,
)

CODE = "derived_run_mismatch"
LEAF = {"name": "Leaf", "input_schema": {"type": "object"}, "start": "now",
        "steps": [{"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}]}


@pytest.fixture
def world(worker, tenant):
    agent = publish_agent(worker.engine, tenant, agent_spec("echo"))
    workflow, _ = publish_workflow(worker.engine, tenant, LEAF)
    parent = uuid.uuid4()
    worker.run_store.create_run(tenant, uuid.UUID(agent), 1, "go", parent)
    yield {"agent": agent, "workflow": workflow, "parent": str(parent)}
    cleanup_definitions(worker.engine, tenant)


def run(coroutine) -> Any:
    return asyncio.run(coroutine)


def agent_step(tenant, world, prompt="task"):
    return run(resolve_agent_step(world["parent"], tenant, "ask", world["agent"], None, prompt, None))


def sub_step(tenant, world, value={"v": 1}):
    return run(resolve_child_step(world["parent"], tenant, "sub", world["workflow"], 1, value, None, "", 0, 5))


def agent_tool(tenant, world, text="task"):
    return run(agent_tool_resolve_step(
        world["parent"], tenant, "call_1", "helper", world["agent"], "latest", 5, text))


def workflow_tool(tenant, world, value={"v": 1}):
    return run(workflow_tool_resolve_step(
        world["parent"], tenant, "call_1", "flow", world["workflow"], "latest", 5, value))


RESOLVERS = {
    "agent_step": (agent_step, lambda p: scoped_child_run_id(p, EMPTY_SCOPE, "ask"), "found", "other task"),
    "sub_workflow": (sub_step, lambda p: scoped_child_run_id(p, EMPTY_SCOPE, "sub"), "found", {"v": 2}),
    "agent_tool": (agent_tool, lambda p: agent_tool_child_run_id(p, "call_1"), "ok", "other task"),
    "workflow_tool": (workflow_tool, lambda p: workflow_tool_child_run_id(p, "call_1"), "ok", {"v": 2}),
}


@pytest.mark.parametrize("name", sorted(RESOLVERS))
def test_a_replayed_step_adopts_its_own_child(worker, tenant, world, name):
    call, child_id, ok, _ = RESOLVERS[name]
    first = call(tenant, world)
    assert first[ok] is True and first["child_run_id"] == child_id(world["parent"])
    assert call(tenant, world) == first


@pytest.mark.parametrize("name", sorted(RESOLVERS))
def test_a_step_refuses_a_child_made_from_other_input(worker, tenant, world, name):
    call, _, ok, other = RESOLVERS[name]
    assert call(tenant, world)[ok] is True
    refused = call(tenant, world, other)
    assert refused[ok] is False and refused["code"] == CODE


@pytest.mark.parametrize("name", sorted(RESOLVERS))
@pytest.mark.parametrize("owner", ["same_tenant", "other_tenant"])
def test_a_step_refuses_a_run_that_is_not_its_child(worker, tenant, world, name, owner):
    call, child_id, ok, _ = RESOLVERS[name]
    holder = tenant if owner == "same_tenant" else f"{tenant}_other"
    taken = uuid.UUID(child_id(world["parent"]))
    if name in ("agent_step", "agent_tool"):
        worker.run_store.create_run(holder, uuid.UUID(world["agent"]), 1, "task", taken)
    else:
        worker.run_store.create_workflow_run(holder, world["workflow"], 1, '{"v":1}', taken)
    try:
        refused = call(tenant, world)
        assert refused[ok] is False and refused["code"] == CODE
    finally:
        if holder != tenant:
            from worker_tests.conftest import cleanup_tenant

            cleanup_tenant(worker.engine, holder)


def test_the_codes_have_fixed_messages():
    assert WORKFLOW_FAILURES[CODE][0] == "failed" and EVAL_FAILURES[CODE][0] == "failed"


@pytest.mark.parametrize("target", ["agent", "workflow"])
def test_an_eval_batch_refuses_a_run_that_is_not_its_case(worker, tenant, world, target):
    case = str(uuid.uuid4())
    taken = uuid.UUID(eval_child_run_id(world["parent"], case))
    worker.run_store.create_run(tenant, uuid.UUID(world["agent"]), 1, "q", taken)
    cases = [{"id": case, "input": json.dumps({"v": 1})}]
    with pytest.raises(EvalRunError) as exc:
        if target == "agent":
            run(create_children_step(world["parent"], tenant, world["agent"], 1, None, cases, None))
        else:
            run(create_workflow_children_step(world["parent"], tenant, world["workflow"], 1, cases, None))
    assert exc.value.code == CODE
    assert not is_transient(exc.value)  # the step's retries (DB_STEP_RETRY) do not repeat a refusal


@pytest.mark.parametrize("step_type", ["agent", "workflow"])
def test_a_workflow_run_fails_the_step_with_the_stable_code(worker, client, tenant, world, step_type):
    step = (
        {"id": "ask", "type": "agent", "agent_id": world["agent"], "input": {"prompt": "task"}}
        if step_type == "agent"
        else {"id": "ask", "type": "workflow", "workflow_id": world["workflow"], "input": {}}
    )
    workflow_id, version_id = publish_workflow(
        worker.engine, tenant, {"name": "Top", "input_schema": {"type": "object"}, "start": "ask", "steps": [step]})
    run_id = uuid.uuid4()
    taken = uuid.UUID(scoped_child_run_id(str(run_id), EMPTY_SCOPE, "ask"))
    worker.run_store.create_run(tenant, uuid.UUID(world["agent"]), 1, "task", taken)

    enqueue_workflow_run(client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id, version_id=version_id,
                         input_value={}, app_version=APP_VERSION, run_id=run_id)

    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "failed"
    end = next(d for _s, key, _t, d in event_rows(worker.engine, run_id) if key == "end")
    assert end["error_code"] == CODE
    assert worker.run_store.get_run(tenant, taken)["status"] == "queued"  # left as it was
