"""Workflows as tools (eap_worker.workflow_tools): an agent calls published workflows as child runs.

In-process worker. Parents use the scripted `test:supervisor` model (one tool call per response with `{"input": ...}`,
then an answer listing every tool result) or `test:mcp` (one call with any arguments).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from eap_schemas import AgentSpec
from eap_schemas.workflow_tools import workflow_tool_child_run_id
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, wait_for, wait_terminal
from worker_tests.test_agent_tools import ask, event_types, run_parent, supervisor_spec
from worker_tests.test_workflow_run import _register_fake
from worker_tests.workflow_run_helpers import (
    agent_spec,
    cleanup_definitions,
    decide,
    enqueue_workflow_run,
    publish_agent,
    publish_workflow,
    wait_event,
)

ECHO = "test.tool_echo"


@pytest.fixture
def defs(worker, tenant, monkeypatch):
    _register_fake(worker, monkeypatch, ECHO)
    yield
    cleanup_definitions(worker.engine, tenant)


def step(value: Any, sid: str = "say", **extra: Any) -> dict[str, Any]:
    return {"id": sid, "type": "tool", "tool_id": ECHO, "input": {"value": value}, **extra}


def workflow(*steps: dict[str, Any], name: str = "Reply") -> dict[str, Any]:
    schema = {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"]}
    return {"name": name, "input_schema": schema, "start": steps[0]["id"], "steps": list(steps)}


def reply() -> dict[str, Any]:
    """Returns {"echo": <input>}."""
    return workflow(step({"echo": {"$ref": "input.input"}}))


def gated() -> dict[str, Any]:
    gate = {"id": "check_gate_wait", "type": "approval", "prompt": "Go?", "timeout_hours": 1, "next": "say"}
    return workflow(gate, step({"$ref": "input.input"}), name="Gated")


def publish(worker, tenant: str, definition: dict[str, Any], **kw: Any) -> str:
    return publish_workflow(worker.engine, tenant, definition, **kw)[0]


def agent(*refs: dict[str, Any], name: str = "Boss") -> dict[str, Any]:
    spec = {**supervisor_spec(name=name), "workflow_tools": list(refs)}
    spec.pop("agent_tools", None)
    AgentSpec.model_validate(spec)
    return spec


def kids(worker, tenant: str, run_id) -> list[dict[str, Any]]:
    return worker.run_store.list_runs(tenant, parent_run_id=run_id)


def completed_events(worker, run_id) -> list[dict[str, Any]]:
    return [d for _s, _k, t, d in event_rows(worker.engine, run_id) if t == "workflow_tool_completed"]


def test_the_workflow_runs_as_a_child_and_its_output_reaches_the_model(worker, client, tenant, defs):
    wf = publish(worker, tenant, reply())
    run = run_parent(worker, client, tenant, agent({"workflow_id": wf}), ask(("reply", "ping")))
    assert run["status"] == "completed", run["error"]
    (child,) = kids(worker, tenant, run["_id"])
    call_id = child["parent_step_id"]
    assert child["id"] == workflow_tool_child_run_id(str(run["_id"]), call_id)
    assert child["kind"] == "workflow" and child["workflow_id"] == wf and child["workflow_version"] == 1
    assert child["status"] == "completed" and json.loads(child["input"]) == {"input": "ping"}
    (result,) = [d for _s, _k, t, d in event_rows(worker.engine, run["_id"]) if t == "tool_result"]
    assert result["content"] == {"run_id": child["id"], "status": "completed", "output": {"echo": "ping"}}
    events = {k: (t, d) for _s, k, t, d in event_rows(worker.engine, run["_id"])}
    started = events[f"workflow_tool:{call_id}:started"][1]
    assert started["child_run_id"] == child["id"] and started["workflow_name"] == "Reply"
    assert started["depth"] == 1 and started["mode"] == "wait"
    assert events[f"workflow_tool:{call_id}:completed"][1]["status"] == "completed"
    # The child's events are its own stream, not the agent run's.
    assert ("end", "run_completed") in event_types(worker.engine, child["id"])
    assert {str(o.event.run_id) for o in worker.event_log.list_root_events(tenant, run["_id"])} == {str(run["_id"])}

    from eap_run_store.trace import TraceReader

    spans = TraceReader(worker.engine).read(tenant, run["_id"])["spans"]
    tool_span = next(s for s in spans if s["kind"] == "tool_call" and s["attributes"].get("workflow_tool"))
    child_span = next(s for s in spans if s["id"] == f"run:{child['id']}")
    assert child_span["parent_id"] == tool_span["id"] and tool_span["attributes"]["child_run_id"] == child["id"]


def test_the_workflows_input_schema_is_the_tools_parameters(worker, client, tenant, defs):
    wf = publish(worker, tenant, reply())
    spec = agent({"workflow_id": wf, "name": "say_it", "description": "Say it."})
    spec["model"]["name"] = "mcp"
    run = run_parent(worker, client, tenant, spec, json.dumps({"tool": "say_it", "args": {"input": "x"}}))
    assert run["status"] == "completed", run["error"]
    assert "Tools offered: say_it." in run["output"]
    bad = run_parent(worker, client, tenant, spec, json.dumps({"tool": "say_it", "args": {"input": 7}}))
    assert bad["status"] == "completed", bad["error"]
    assert "[workflow_tool_input_invalid]" in bad["output"] and "7" not in bad["output"].split("invalid]")[1]
    assert kids(worker, tenant, bad["_id"]) == []


def test_pinned_and_latest_versions(worker, client, tenant, defs):
    wf = publish(worker, tenant, reply())
    publish(worker, tenant, workflow(step("v2")), workflow_id=wf, version=2)
    pinned = run_parent(worker, client, tenant, agent({"workflow_id": wf, "version": 1}), ask(("reply", "a")))
    latest = run_parent(worker, client, tenant, agent({"workflow_id": wf}), ask(("reply", "a")))
    assert kids(worker, tenant, pinned["_id"])[0]["workflow_version"] == 1
    assert kids(worker, tenant, latest["_id"])[0]["workflow_version"] == 2


def test_a_failed_workflow_is_a_tool_error_not_a_run_failure(worker, client, tenant, defs):
    wf = publish(worker, tenant, workflow(step({"error": {"code": "sync_failed", "message": "no"}}), name="Fails"))
    run = run_parent(worker, client, tenant, agent({"workflow_id": wf}), ask(("fails", "go")))
    assert run["status"] == "completed", run["error"]
    assert "error: [workflow_tool_failed]" in run["output"] and "sync_failed" in run["output"]
    assert kids(worker, tenant, run["_id"])[0]["status"] == "failed"
    assert completed_events(worker, run["_id"])[0]["error_code"] == "workflow_tool_failed"


def test_max_calls_per_run_and_an_archived_workflow_are_refused(worker, client, tenant, defs):
    wf = publish(worker, tenant, reply())
    run = run_parent(worker, client, tenant, agent({"workflow_id": wf, "max_calls_per_run": 1}),
                     ask(("reply", "1"), ("reply", "2")))
    assert run["status"] == "completed", run["error"]
    assert "[workflow_tool_max_calls]" in run["output"] and len(kids(worker, tenant, run["_id"])) == 1
    with worker.engine.begin() as conn:
        conn.execute(text("UPDATE workflows SET archived = true WHERE id = :w"), {"w": wf})
    run = run_parent(worker, client, tenant, agent({"workflow_id": wf, "name": "reply"}), ask(("reply", "3")))
    assert "[workflow_tool_workflow_archived]" in run["output"] and kids(worker, tenant, run["_id"]) == []


def test_another_tenants_workflow_is_never_run(worker, client, tenant, defs):
    other = f"{tenant}-other"
    foreign = publish(worker, other, reply())
    try:
        run = run_parent(worker, client, tenant, agent({"workflow_id": foreign, "name": "x"}), ask(("x", "y")))
        assert "[workflow_tool_unknown_workflow]" in run["output"]
        with worker.engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM runs WHERE workflow_id = :w"), {"w": foreign}
            ).scalar_one() == 0
    finally:
        cleanup_definitions(worker.engine, other)


def test_the_depth_cap_is_shared_with_sub_workflows(worker, client, tenant, defs, monkeypatch):
    monkeypatch.setenv("EAP_WORKFLOW_MAX_DEPTH", "1")
    wf = publish(worker, tenant, reply())
    inner = publish_via_agent(worker, tenant, wf)
    outer = workflow(
        {"id": "think", "type": "agent", "agent_id": inner, "input": {"prompt": {"$ref": "input.input"}}},
        name="Outer",
    )
    outer_id = publish(worker, tenant, outer)
    run = run_parent(worker, client, tenant, agent({"workflow_id": outer_id}), ask(("outer", ask(("reply", "deep")))))
    assert run["status"] == "completed", run["error"]
    (child,) = kids(worker, tenant, run["_id"])
    (step_run,) = kids(worker, tenant, uuid.UUID(child["id"]))
    assert "[workflow_tool_depth_exceeded]" in step_run["output"]
    assert kids(worker, tenant, uuid.UUID(step_run["id"])) == []


def publish_via_agent(worker, tenant: str, workflow_id: str) -> str:
    return publish_agent(worker.engine, tenant, agent({"workflow_id": workflow_id}, name="Inner"))


def test_the_call_waits_for_an_approval_inside_the_workflow(worker, client, tenant, defs):
    wf = publish(worker, tenant, gated())
    run_id = enqueue_run(
        client, worker.run_store, tenant_id=tenant, spec=agent({"workflow_id": wf, "timeout_seconds": 600}),
        input_text=ask(("gated", "ok then")), app_version=APP_VERSION,
    )
    child = wait_for(lambda: next(iter(kids(worker, tenant, run_id)), None), timeout=60)
    child_id = uuid.UUID(child["id"])
    wait_event(worker.engine, child_id, "step:check_gate_wait:waiting")
    assert worker.run_store.get_run(tenant, run_id)["status"] == "running"
    # The inbox row is the child's, under the agent run's tree, so the agent run reads as waiting for approval.
    from eap_run_store import ApprovalStore

    (row,) = ApprovalStore(worker.engine).list_for_run(tenant, str(run_id), open_only=True)
    assert row["run_id"] == str(child_id) and row["workflow_id"] == wf
    assert worker.run_store.get_run(tenant, run_id)["display_status"] == "waiting_approval"
    decide(worker.event_log, client, tenant_id=tenant, run_id=child_id, step_id="check_gate_wait")
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
    assert run["status"] == "completed", run["error"]
    assert '"output": "ok then"' in run["output"]


def test_a_timeout_cancels_the_child_and_closes_its_approval(worker, client, tenant, defs):
    wf = publish(worker, tenant, gated())
    spec = agent({"workflow_id": wf, "timeout_seconds": 3})
    run = run_parent(worker, client, tenant, spec, ask(("gated", "x")), timeout=120)
    assert run["status"] == "completed", run["error"]
    assert "error: [workflow_tool_timeout]" in run["output"]
    (child,) = kids(worker, tenant, run["_id"])
    assert child["status"] == "failed"
    end = [d for _s, k, _t, d in event_rows(worker.engine, child["id"]) if k == "end"]
    assert end and end[0]["error_code"] == "run_cancelled"
    from eap_run_store import ApprovalStore

    assert ApprovalStore(worker.engine).list_for_run(tenant, str(run["_id"]), open_only=True) == []


def test_background_returns_a_run_reference_and_the_workflow_outlives_the_agent_run(worker, client, tenant, defs):
    wf = publish(worker, tenant, gated())
    run = run_parent(worker, client, tenant, agent({"workflow_id": wf, "mode": "background"}),
                     ask(("gated", "later")))
    assert run["status"] == "completed", run["error"]
    (child,) = kids(worker, tenant, run["_id"])
    assert f'"run_id": "{child["id"]}", "status": "started"' in run["output"]
    assert completed_events(worker, run["_id"])[0]["status"] == "started"
    child_id = uuid.UUID(child["id"])
    wait_event(worker.engine, child_id, "step:check_gate_wait:waiting")
    decide(worker.event_log, client, tenant_id=tenant, run_id=child_id, step_id="check_gate_wait")
    done = wait_terminal(worker.run_store, tenant, child_id, timeout=90)
    assert done["status"] == "completed" and json.loads(done["output"]) == "later"


def test_cancelling_the_tree_ends_the_child_workflow_too(worker, client, tenant, defs):
    """The cancel of a parent run tree (what a cancelled workflow above an agent step does): DBOS cascade, then the
    guarded terminal write of every descendant."""
    from dbos import DBOS

    from eap_run_store import CANCEL_EVENT_KEY

    wf = publish(worker, tenant, gated())
    run_id = enqueue_run(
        client, worker.run_store, tenant_id=tenant, spec=agent({"workflow_id": wf, "timeout_seconds": 600}),
        input_text=ask(("gated", "x")), app_version=APP_VERSION,
    )
    child = wait_for(lambda: next(iter(kids(worker, tenant, run_id)), None), timeout=60)
    wait_event(worker.engine, uuid.UUID(child["id"]), "step:check_gate_wait:waiting")
    worker.event_log.append(tenant, run_id, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "test"})
    DBOS.cancel_workflow(str(run_id), cancel_children=True)
    worker.run_store.cancel_run_tree(tenant, run_id)
    assert worker.run_store.get_run(tenant, run_id)["status"] == "failed"
    assert worker.run_store.get_run(tenant, uuid.UUID(child["id"]))["status"] == "failed"
    assert DBOS.get_workflow_status(child["id"]).status == "CANCELLED"


def looped(workflow_tool_agent: str) -> dict[str, Any]:
    """A workflow whose loop body runs the agent once (a run that never waits for a person)."""
    body = {"start": "think", "steps": [
        {"id": "think", "type": "agent", "agent_id": workflow_tool_agent, "input": {"prompt": {"$ref": "loop.each.item"}}}
    ]}
    schema = {"type": "object", "properties": {"items": {"type": "array"}}, "required": ["items"]}
    each = {"id": "each", "type": "foreach", "items": {"$ref": "input.items"}, "max_items": 1, "body": body}
    return {"name": "Looped", "input_schema": schema, "start": "each", "steps": [each]}


def test_a_run_that_never_waits_for_a_person_is_refused_a_workflow_that_asks_one(worker, client, tenant, defs):
    wf = publish(worker, tenant, gated())
    inner = publish_agent(worker.engine, tenant, agent({"workflow_id": wf}, name="Inner"))
    outer_id, version_id = publish_workflow(worker.engine, tenant, looped(inner))
    run_id = enqueue_workflow_run(
        client, worker.run_store, tenant_id=tenant, workflow_id=outer_id, version_id=version_id,
        input_value={"items": [ask(("gated", "x"))]}, app_version=APP_VERSION,
    )
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
    assert run["status"] == "completed", run["error"]
    (step_run,) = kids(worker, tenant, run_id)
    assert "[workflow_tool_needs_person]" in step_run["output"]
    assert kids(worker, tenant, uuid.UUID(step_run["id"])) == []


def test_a_sub_workflow_inside_the_called_workflow_nests_and_counts_the_agent_run(worker, client, tenant, defs):
    leaf = publish(worker, tenant, reply())
    middle = publish(worker, tenant, workflow(
        {"id": "sub", "type": "workflow", "workflow_id": leaf, "input": {"input": {"$ref": "input.input"}}}, name="Middle",
    ))
    run = run_parent(worker, client, tenant, agent({"workflow_id": middle}), ask(("middle", "deep")))
    assert run["status"] == "completed", run["error"]
    assert '"echo": "deep"' in run["output"]
    (child,) = kids(worker, tenant, run["_id"])
    (grandchild,) = kids(worker, tenant, uuid.UUID(child["id"]))
    starts = {r: next(d for _s, k, _t, d in event_rows(worker.engine, r) if k == "start")
              for r in (child["id"], grandchild["id"])}
    assert starts[child["id"]]["depth"] == 1 and starts[grandchild["id"]]["depth"] == 2


def test_the_childs_grants_are_the_workflows_intersected_with_the_agent_runs(worker, client, tenant, defs, monkeypatch):
    from eap_iam import ResourceRef, UseGrant
    from eap_iam.testing import FakeGrantEngine

    from eap_worker import grants

    engine = FakeGrantEngine()
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    grants.set_policy_engine(engine)
    try:
        wf = publish(worker, tenant, reply())
        spec = agent({"workflow_id": wf})
        agent_id = publish_agent(worker.engine, tenant, spec)

        async def grant(kind: str, subject: str, *secrets: str) -> None:
            for name in secrets:
                await engine.grant_use(
                    UseGrant(ResourceRef(kind, subject, tenant), ResourceRef("secret", name, tenant))
                )

        asyncio.run(grant("agent", agent_id, "both", "agent_only"))
        asyncio.run(grant("workflow", wf, "both", "workflow_only"))
        run = run_parent(worker, client, tenant, spec, ask(("reply", "g")), agent_id=agent_id)
        assert run["status"] == "completed", run["error"]
        (child,) = kids(worker, tenant, run["_id"])
        stored = worker.run_store.get_grant_set(tenant, uuid.UUID(child["id"]))
        assert stored["subject"]["kind"] == "workflow" and stored["secrets"] == ["both"]
    finally:
        grants.set_policy_engine(None)
