"""The `workflow` step at run time: a published child workflow runs as a child run, and its result is the step's."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from eap_iam.testing import FakeGrantEngine
from sqlalchemy import text

from eap_run_store import CANCEL_EVENT_KEY
from eap_schemas.workflow_scope import EMPTY_SCOPE, child_scope, scoped_child_run_id
from eap_worker import grants
from worker_tests.conftest import APP_VERSION, event_rows, wait_for, wait_terminal
from worker_tests.test_workflow_run import _register_fake
from worker_tests.workflow_run_helpers import (
    cleanup_definitions,
    decide,
    enqueue_workflow_run,
    publish_workflow,
    wait_event,
)

ECHO = "test.sub_echo"


@pytest.fixture
def defs(worker, tenant, monkeypatch):
    _register_fake(worker, monkeypatch, ECHO)
    yield
    cleanup_definitions(worker.engine, tenant)


def echo(sid: str, value: Any, nxt: str | None = None, **extra: Any) -> dict[str, Any]:
    return {"id": sid, "type": "tool", "tool_id": ECHO, "input": {"value": value}, "next": nxt, **extra}


def call(sid: str, workflow_id: str, nxt: str | None = None, version: int | None = None, **extra: Any) -> dict[str, Any]:
    extra.setdefault("input", {"value": {"$ref": "input.value"}})
    return {"id": sid, "type": "workflow", "workflow_id": workflow_id, "version": version, "next": nxt, **extra}


def spec(*steps: dict[str, Any], name: str = "Flow", schema: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"name": name, "input_schema": schema or {"type": "object"}, "start": steps[0]["id"], "steps": list(steps)}


def leaf(name: str = "Leaf") -> dict[str, Any]:
    """Returns its input's `value`."""
    return spec(echo("say", {"$ref": "input.value"}), name=name)


def publish(worker, tenant: str, definition: dict[str, Any], **kw: Any) -> tuple[str, str]:
    return publish_workflow(worker.engine, tenant, definition, **kw)


def start(worker, client, tenant: str, definition: dict[str, Any], value: Any = "hi") -> uuid.UUID:
    workflow_id, version_id = publish(worker, tenant, definition)
    return enqueue_workflow_run(
        client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id, version_id=version_id,
        input_value={"value": value}, app_version=APP_VERSION,
    )


def finish(worker, tenant: str, run_id) -> dict[str, Any]:
    return wait_terminal(worker.run_store, tenant, run_id)


def data(worker, run_id, key: str) -> dict[str, Any]:
    return next(d for _s, k, _t, d in event_rows(worker.engine, run_id) if k == key)


def keys(worker, run_id) -> list[str]:
    return [k for _s, k, _t, _d in event_rows(worker.engine, run_id)]


def children(worker, tenant: str, run_id) -> list[dict[str, Any]]:
    return worker.run_store.list_runs(tenant, parent_run_id=run_id)


def error_code(worker, run_id) -> str:
    return data(worker, run_id, "end")["error_code"]


def archive(worker, workflow_id: str) -> None:
    with worker.engine.begin() as conn:
        conn.execute(text("UPDATE workflows SET archived = true WHERE id = :w"), {"w": workflow_id})


# ------------------------------------------------------------------------------------------------ success


def test_the_childs_output_is_the_steps_output(worker, client, tenant, defs):
    child_id, _ = publish(worker, tenant, leaf())
    run_id = start(worker, client, tenant, spec(
        call("sub", child_id, "use"), echo("use", {"got": {"$ref": "steps.sub.output"}})), "hello")
    run = finish(worker, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert json.loads(run["output"]) == {"got": "hello"}

    expected = scoped_child_run_id(str(run_id), EMPTY_SCOPE, "sub")  # from the parent run and the step alone
    started = data(worker, run_id, "step:sub:started")
    assert started["child_run_id"] == expected and started["step_type"] == "workflow"
    assert started["workflow_id"] == child_id and started["workflow_version"] == 1
    completed = data(worker, run_id, "step:sub:completed")
    assert completed["output"] == "hello" and completed["child_status"] == "completed"
    assert data(worker, run_id, "start")["sub_workflows"] == {child_id: 1}

    (child,) = children(worker, tenant, run_id)
    assert child["id"] == expected and child["kind"] == "workflow" and child["parent_step_id"] == "sub"
    assert child["workflow_id"] == child_id and child["workflow_version"] == 1 and child["status"] == "completed"
    assert json.loads(child["input"]) == {"value": "hello"}
    # The child's events are its own: gap-free, and its steps never show up in the parent's log.
    assert keys(worker, uuid.UUID(expected))[0] == "start" and "step:say:completed" not in keys(worker, run_id)
    assert expected not in {r["id"] for r in worker.run_store.list_runs(tenant)}
    parent_stream = {str(o.event.run_id) for o in worker.event_log.list_root_events(tenant, run_id)}
    assert parent_stream == {str(run_id)}
    own = worker.event_log.list_root_events(tenant, uuid.UUID(expected))
    positions = [o.position for o in own]
    assert positions == sorted(set(positions)) and len(positions) == len(keys(worker, uuid.UUID(expected)))


def test_an_unpinned_child_runs_the_version_that_was_latest_when_the_parent_started(worker, client, tenant, defs):
    child_id, _ = publish(worker, tenant, leaf())
    inner_id, _ = publish(worker, tenant, spec(call("deep", child_id), name="Middle"))
    gate = {"id": "hold", "type": "approval", "prompt": "Go?", "timeout_hours": 1, "next": "sub"}
    run_id = start(worker, client, tenant, spec(gate, call("sub", inner_id)))
    wait_event(worker.engine, run_id, "step:hold:waiting")
    publish(worker, tenant, spec(echo("say", "v2"), name="Leaf"), workflow_id=child_id, version=2)
    publish(worker, tenant, spec(echo("say", "middle v2"), name="Middle"), workflow_id=inner_id, version=2)
    decide(worker.event_log, client, tenant_id=tenant, run_id=run_id, step_id="hold")
    run = finish(worker, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert json.loads(run["output"]) == "hi"  # both versions pinned at the top run's start, the grandchild's too
    assert data(worker, run_id, "start")["sub_workflows"] == {inner_id: 1, child_id: 1}
    (middle,) = children(worker, tenant, run_id)
    (grandchild,) = children(worker, tenant, uuid.UUID(middle["id"]))
    assert middle["workflow_version"] == 1 and grandchild["workflow_version"] == 1


def test_a_pinned_child_runs_that_version(worker, client, tenant, defs):
    child_id, _ = publish(worker, tenant, leaf())
    publish(worker, tenant, spec(echo("say", "v2"), name="Leaf"), workflow_id=child_id, version=2)
    run = finish(worker, tenant, start(worker, client, tenant, spec(call("sub", child_id, version=1))))
    assert run["status"] == "completed" and json.loads(run["output"]) == "hi"


def test_foreach_starts_one_child_per_item(worker, client, tenant, defs):
    child_id, _ = publish(worker, tenant, leaf())
    each = {"id": "each", "type": "foreach", "items": {"$ref": "input.value"}, "max_items": 5, "concurrency": 2,
            "body": {"start": "sub", "steps": [call("sub", child_id, input={"value": {"$ref": "loop.each.item"}})]}}
    run_id = start(worker, client, tenant, spec(each), ["a", "b", "c"])
    run = finish(worker, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert json.loads(run["output"]) == ["a", "b", "c"]
    found = {c["id"]: c["parent_step_id"] for c in children(worker, tenant, run_id)}
    assert found == {
        scoped_child_run_id(str(run_id), child_scope(EMPTY_SCOPE, "each", i), "sub"): f"each.{i}/sub" for i in range(3)
    }


def test_parallel_branches_each_run_a_child(worker, client, tenant, defs):
    child_id, _ = publish(worker, tenant, leaf())
    fan = {"id": "fan", "type": "parallel", "branches": ["left", "right"], "join": "join"}
    run_id = start(worker, client, tenant, spec(
        fan, call("left", child_id, "join", input={"value": "l"}), call("right", child_id, "join", input={"value": "r"}),
        echo("join", [{"$ref": "steps.left.output"}, {"$ref": "steps.right.output"}])))
    run = finish(worker, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert json.loads(run["output"]) == ["l", "r"] and len(children(worker, tenant, run_id)) == 2


# ------------------------------------------------------------------------------------------------ failure, skip


def failing_leaf() -> dict[str, Any]:
    return spec(echo("boom", {"error": {"code": "sync_failed", "message": "the sync failed"}}), name="Fails")


def test_a_failed_child_fails_the_step(worker, client, tenant, defs):
    child_id, _ = publish(worker, tenant, failing_leaf())
    run_id = start(worker, client, tenant, spec(call("sub", child_id, "after", input={}), echo("after", 1)))
    run = finish(worker, tenant, run_id)
    assert run["status"] == "failed" and error_code(worker, run_id) == "child_run_failed"
    failed = data(worker, run_id, "step:sub:failed")
    child = scoped_child_run_id(str(run_id), EMPTY_SCOPE, "sub")
    assert failed["child_run_id"] == child and failed["child_error_code"] == "sync_failed"
    assert "sync_failed" in run["error"] and "step:after:started" not in keys(worker, run_id)


def test_on_error_continue_keeps_the_childs_failure_as_the_output(worker, client, tenant, defs):
    child_id, _ = publish(worker, tenant, failing_leaf())
    run_id = start(worker, client, tenant, spec(
        call("sub", child_id, "after", input={}, on_error="continue"),
        echo("after", {"$ref": "steps.sub.output.error.code"})))
    run = finish(worker, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert json.loads(run["output"]) == "child_run_failed"
    completed = data(worker, run_id, "step:sub:completed")
    assert completed["outcome"] == "error_kept" and completed["error_code"] == "child_run_failed"
    assert completed["output"]["error"]["child_error_code"] == "sync_failed"
    assert completed["child_status"] == "failed"


def test_a_skipped_child_completes_the_step_and_not_the_parent_as_skipped(worker, client, tenant, defs, monkeypatch):
    monkeypatch.setitem(worker.__dict__, "allowed_tools", frozenset(worker.registry.tool_ids()))
    returns = {"id": "ret_dry", "type": "tool", "tool_id": "workflow.return",
               "input": {"value": {"reason": "nothing new"}, "outcome": "skipped"}}
    child_id, _ = publish(worker, tenant, spec(returns, name="Skips"))
    run_id = start(worker, client, tenant, spec(call("sub", child_id, "after", input={}), echo("after", "done")))
    run = finish(worker, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    completed = data(worker, run_id, "step:sub:completed")
    assert completed["child_status"] == "skipped" and "outcome" not in completed
    assert completed["output"] == {"reason": "nothing new"}
    (child,) = children(worker, tenant, run_id)
    assert child["status"] == "skipped"


# ------------------------------------------------------------------------------------------------ refusals


def test_input_that_does_not_fit_the_childs_schema_starts_no_child(worker, client, tenant, defs):
    schema = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}
    child_id, _ = publish(worker, tenant, spec(echo("say", 1), name="Typed", schema=schema))
    run_id = start(worker, client, tenant, spec(call("sub", child_id, on_error="continue")), 42)
    run = finish(worker, tenant, run_id)
    assert run["status"] == "failed" and error_code(worker, run_id) == "child_input_invalid"
    assert "value" in run["error"] and "42" not in run["error"]  # the path and keyword, never the value
    assert children(worker, tenant, run_id) == []


@pytest.mark.parametrize("case", ["archived", "unpublished", "missing", "other_tenant"])
def test_a_child_that_cannot_run_fails_the_step(worker, client, tenant, defs, case):
    other = f"{tenant}_other"
    if case == "missing":
        child_id, code = str(uuid.uuid4()), "workflow_not_found"
    elif case == "other_tenant":
        child_id, code = publish(worker, other, leaf())[0], "workflow_not_found"
    else:
        child_id, _ = publish(worker, tenant, leaf())
        if case == "archived":
            archive(worker, child_id)
            code = "workflow_archived"
        else:
            with worker.engine.begin() as conn:
                conn.execute(text("DELETE FROM workflow_versions WHERE workflow_id = :w"), {"w": child_id})
            code = "workflow_not_published"
    try:
        run_id = start(worker, client, tenant, spec(call("sub", child_id)))
        assert finish(worker, tenant, run_id)["status"] == "failed"
        assert error_code(worker, run_id) == code and children(worker, tenant, run_id) == []
    finally:
        cleanup_definitions(worker.engine, other)


def test_nesting_is_bounded_at_run_time(worker, client, tenant, defs, monkeypatch):
    monkeypatch.setenv("EAP_WORKFLOW_MAX_DEPTH", "2")  # read once, at the top run's start
    one, _ = publish(worker, tenant, leaf("L3"))
    two, _ = publish(worker, tenant, spec(call("sub", one), name="L2"))
    three, _ = publish(worker, tenant, spec(call("sub", two), name="L1"))
    ok = start(worker, client, tenant, spec(call("sub", two)))
    assert finish(worker, tenant, ok)["status"] == "completed"
    run_id = start(worker, client, tenant, spec(call("sub", three), name="Top"))
    run = finish(worker, tenant, run_id)
    assert run["status"] == "failed" and "workflow_depth_exceeded" in json.dumps(data(worker, run_id, "end"))


def test_a_cycle_that_reached_the_database_stops_at_the_depth_limit(worker, client, tenant, defs, monkeypatch):
    monkeypatch.setenv("EAP_WORKFLOW_MAX_DEPTH", "3")
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    publish(worker, tenant, spec(call("sub", b), name="A"), workflow_id=a)
    publish(worker, tenant, spec(call("sub", a), name="B"), workflow_id=b)
    run_id = start(worker, client, tenant, spec(call("sub", a), name="Top"))
    assert finish(worker, tenant, run_id)["status"] == "failed"
    with worker.engine.connect() as conn:
        count = conn.execute(text("SELECT count(*) FROM runs WHERE tenant_id = :t"), {"t": tenant}).scalar_one()
    assert count == 4  # the top run and three levels below it


# ------------------------------------------------------------------------------------------------ approvals, cancel


def waiting_leaf() -> dict[str, Any]:
    gate = {"id": "ok", "type": "approval", "prompt": "Child may go?", "timeout_hours": 1, "next": "say"}
    return spec(gate, echo("say", {"$ref": "input.value"}), name="Waits")


def test_an_approval_inside_the_child_belongs_to_the_top_runs_inbox(worker, client, tenant, defs):
    inner, _ = publish(worker, tenant, waiting_leaf())
    middle, _ = publish(worker, tenant, spec(call("deep", inner), name="Middle"))
    run_id = start(worker, client, tenant, spec(call("sub", middle)))
    child_id = scoped_child_run_id(str(run_id), EMPTY_SCOPE, "sub")
    grandchild = uuid.UUID(scoped_child_run_id(child_id, EMPTY_SCOPE, "deep"))
    wait_event(worker.engine, grandchild, "step:ok:waiting")
    with worker.engine.connect() as conn:
        row = conn.execute(text("SELECT root_run_id, workflow_id FROM pending_approvals WHERE run_id = :r"),
                           {"r": str(grandchild)}).one()
    assert str(row.root_run_id) == str(run_id) and str(row.workflow_id) == inner
    for shown in (run_id, uuid.UUID(child_id), grandchild):  # every level shows that it waits
        assert worker.run_store.get_run(tenant, shown)["display_status"] == "waiting_approval", shown
    decide(worker.event_log, client, tenant_id=tenant, run_id=grandchild, step_id="ok")
    run = finish(worker, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert json.loads(run["output"]) == "hi"


def cancel(worker, tenant: str, run_id) -> None:
    """What POST /runs/{id}/cancel does."""
    from dbos import DBOS

    worker.event_log.append(tenant, run_id, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "alice"})
    DBOS.cancel_workflow(str(run_id), cancel_children=True)
    worker.run_store.cancel_run_tree(tenant, run_id)


def test_cancelling_the_parent_cancels_the_running_children(worker, client, tenant, defs):
    inner, _ = publish(worker, tenant, waiting_leaf())
    run_id = start(worker, client, tenant, spec(call("sub", inner)))
    child = uuid.UUID(scoped_child_run_id(str(run_id), EMPTY_SCOPE, "sub"))
    wait_event(worker.engine, child, "step:ok:waiting")
    cancel(worker, tenant, run_id)
    for each in (run_id, child):
        run = finish(worker, tenant, each)
        assert run["status"] == "failed" and error_code(worker, each) == "run_cancelled"
    _assert_workflow_cancelled(str(child))


def _assert_workflow_cancelled(workflow_id: str) -> None:
    from dbos import DBOS

    wait_for(lambda: DBOS.get_workflow_status(workflow_id).status == "CANCELLED", what="child workflow cancelled")


@pytest.mark.parametrize("on_error", ["fail", "continue"])
def test_cancelling_only_the_child_maps_to_the_step(worker, client, tenant, defs, on_error):
    inner, _ = publish(worker, tenant, waiting_leaf())
    run_id = start(worker, client, tenant, spec(
        call("sub", inner, "after", on_error=on_error), echo("after", "went on")))
    child = uuid.UUID(scoped_child_run_id(str(run_id), EMPTY_SCOPE, "sub"))
    wait_event(worker.engine, child, "step:ok:waiting")
    cancel(worker, tenant, child)
    run = finish(worker, tenant, run_id)
    if on_error == "fail":
        assert run["status"] == "failed" and error_code(worker, run_id) == "child_run_cancelled"
    else:
        assert run["status"] == "completed", run["error"]
        assert data(worker, run_id, "step:sub:completed")["error_code"] == "child_run_cancelled"


# ------------------------------------------------------------------------------------------------ grants


@pytest.fixture
def engine(monkeypatch):
    fake = FakeGrantEngine()
    grants.set_policy_engine(fake)
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    yield fake
    grants.set_policy_engine(None)


def test_a_child_gets_its_own_grants_intersected_with_the_parents(worker, client, tenant, defs, engine):
    leaf_id, _ = publish(worker, tenant, leaf())
    middle_id, _ = publish(worker, tenant, spec(call("deep", leaf_id), name="Middle"))
    top_id = str(uuid.uuid4())
    publish(worker, tenant, spec(call("sub", middle_id), name="Top"), workflow_id=top_id)
    for workflow_id, names in ((top_id, ("a", "b", "c")), (middle_id, ("b", "c", "d")), (leaf_id, ("a", "c", "d"))):
        for name in names:
            engine.grants.add(("workflow", workflow_id, "secret", name))
    with worker.engine.connect() as conn:
        version_id = conn.execute(text("SELECT id FROM workflow_versions WHERE workflow_id = :w"), {"w": top_id}).scalar_one()
    run_id = enqueue_workflow_run(
        client, worker.run_store, tenant_id=tenant, workflow_id=top_id, version_id=version_id,
        input_value={"value": "x"}, app_version=APP_VERSION)
    assert finish(worker, tenant, run_id)["status"] == "completed"
    (middle,) = children(worker, tenant, run_id)
    (grandchild,) = children(worker, tenant, uuid.UUID(middle["id"]))
    sets = [worker.run_store.get_grant_set(tenant, uuid.UUID(str(i)))["secrets"] for i in
            (run_id, middle["id"], grandchild["id"])]
    assert sets == [["a", "b", "c"], ["b", "c"], ["c"]]
    # The child acts for whoever the parent acts for, as `run:<parent>`.
    actor = worker.run_store.get_run_actor(tenant, uuid.UUID(middle["id"]))
    assert actor.principal == f"run:{run_id}"


# ------------------------------------------------------------------------------------------------ sleep inside a child


def test_a_parent_may_outlive_its_deadline_by_a_childs_sleep(worker, client, tenant, defs, monkeypatch):
    """A run whose spec sleeps gets one longest sleep on top of its maximum run time; so does the parent of one."""
    monkeypatch.setenv("EAP_WORKFLOW_MAX_RUN_SECONDS", "3")  # read once, at run start
    nap = {"id": "nap", "type": "sleep", "duration": "PT5S", "next": "say"}
    sleeper, _ = publish(worker, tenant, spec(nap, echo("say", {"$ref": "input.value"}), name="Sleeper"))
    middle, _ = publish(worker, tenant, spec(call("deep", sleeper), name="Middle"))
    run_id = start(worker, client, tenant, spec(call("sub", middle, "after"), echo("after", "done")))
    run = finish(worker, tenant, run_id)
    assert run["status"] == "completed", run["error"]
