"""A `workflow` step with a deadline: the child run is cancelled at it, unless it ended first, and no sub-workflow
wait outlives the parent's run deadline."""

from __future__ import annotations

import asyncio
import json
import uuid

from eap_run_store import ApprovalStore, CANCEL_EVENT_KEY
from eap_worker import workflow_run
from worker_tests.conftest import wait_for, wait_terminal
from worker_tests.test_workflow_sub_workflow import (  # noqa: F401 - `defs` is a fixture
    call,
    children,
    data,
    defs,
    echo,
    keys,
    leaf,
    publish,
    spec,
    start,
)
from worker_tests.workflow_run_helpers import decide, wait_event


def _gate_child(worker, tenant, **fields):
    """A child that waits for a person (a minute unless told otherwise)."""
    gate = {"id": "gate", "type": "approval", "prompt": "ok?", "timeout": 60, "next": "say", **fields}
    child_id, _ = publish(worker, tenant, spec(gate, echo("say", {"$ref": "input.value"}), name="Gated"))
    return child_id


def _only_child(worker, tenant, run_id):
    (child,) = wait_for(lambda: children(worker, tenant, run_id) or None, what="the child run")
    return child


def _finished(worker, tenant, run_id, status):
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == status, run
    return run


def test_a_child_that_ends_in_time_is_the_steps_output(worker, client, tenant, defs):
    child_id, _ = publish(worker, tenant, leaf())
    run_id = start(worker, client, tenant, spec(call("sub", child_id, timeout="P1D")), "hi")
    run = _finished(worker, tenant, run_id, "completed")
    assert json.loads(run["output"]) == "hi"
    recorded = data(worker, run_id, "step:sub:deadline")
    assert recorded["step_id"] == "sub" and recorded["deadline"] and "deadline_reason" not in recorded
    assert "timeout_next" not in data(worker, run_id, "step:sub:completed")


def test_at_the_deadline_the_child_is_cancelled_and_the_step_fails(worker, client, tenant, defs):
    child_id = _gate_child(worker, tenant)
    run_id = start(worker, client, tenant, spec(call("sub", child_id, timeout=3, on_error="continue")))
    _finished(worker, tenant, run_id, "failed")
    assert data(worker, run_id, "end")["error_code"] == "child_run_timeout"  # `on_error` is not about the deadline
    child = _only_child(worker, tenant, run_id)
    assert child["status"] == "failed"
    assert data(worker, child["id"], CANCEL_EVENT_KEY) == {"requested_by": "system:timeout"}
    assert data(worker, child["id"], "end")["error_code"] == "run_cancelled"
    assert ApprovalStore(worker.engine).list(tenant)[0] == []


def test_continue_goes_to_the_timeout_step(worker, client, tenant, defs):
    child_id = _gate_child(worker, tenant)
    run_id = start(worker, client, tenant, spec(
        call("sub", child_id, "normal", timeout=3, on_timeout="continue", timeout_next="late"),
        echo("normal", "n"), echo("late", {"$ref": "steps.sub.output"}),
    ))
    run = _finished(worker, tenant, run_id, "completed")
    assert json.loads(run["output"]) == {"timed_out": True}
    completed = data(worker, run_id, "step:sub:completed")
    assert completed["timeout_next"] == "late" and completed["child_status"] == "timed_out"
    assert "step:normal:started" not in keys(worker, run_id)


def test_an_output_that_says_timed_out_does_not_take_the_timeout_path(worker, client, tenant, defs):
    child_id, _ = publish(worker, tenant, leaf())
    run_id = start(worker, client, tenant, spec(
        call("sub", child_id, "normal", timeout=60, on_timeout="continue", timeout_next="late"),
        echo("normal", "n"), echo("late", "l"),
    ), {"timed_out": True})
    run = _finished(worker, tenant, run_id, "completed")
    assert json.loads(run["output"]) == "n"


def test_a_parent_deadline_does_not_outlive_the_parents_run_deadline(worker, client, tenant, defs):
    child_id = _gate_child(worker, tenant)
    definition = {**spec(call("sub", child_id, timeout="P1D", on_timeout="continue", timeout_next="late"),
                         echo("late", "l")), "limits": {"max_run_duration": 8}}
    run_id = start(worker, client, tenant, definition)
    _finished(worker, tenant, run_id, "failed")
    assert data(worker, run_id, "end")["error_code"] == "workflow_deadline_exceeded"
    assert data(worker, run_id, "step:sub:deadline")["deadline_reason"] == "run"
    assert _only_child(worker, tenant, run_id)["status"] == "failed"


def test_a_step_without_a_deadline_is_still_bounded_by_the_run_deadline(worker, client, tenant, defs):
    child_id = _gate_child(worker, tenant)
    definition = {**spec(call("sub", child_id)), "limits": {"max_run_duration": 8}}
    run_id = start(worker, client, tenant, definition)
    _finished(worker, tenant, run_id, "failed")
    assert data(worker, run_id, "end")["error_code"] == "workflow_deadline_exceeded"
    assert "step:sub:deadline" not in keys(worker, run_id)
    assert _only_child(worker, tenant, run_id)["status"] == "failed"


def test_a_childs_long_approval_extends_the_parents_default_run_deadline(worker, client, tenant, defs):
    child_id = _gate_child(worker, tenant, timeout="P45D")
    run_id = start(worker, client, tenant, spec(call("sub", child_id)))
    child = _only_child(worker, tenant, run_id)
    wait_event(worker.engine, child["id"], "step:gate:waiting")
    started = data(worker, run_id, "start")
    assert started["wait_allowance"] == 45 * 86400
    assert "deadline_reason" not in data(worker, child["id"], "step:gate:waiting")
    decide(worker.event_log, client, tenant_id=tenant, run_id=child["id"], step_id="gate")
    _finished(worker, tenant, run_id, "completed")


def test_a_deadline_works_in_a_foreach(worker, client, tenant, defs):
    child_id = _gate_child(worker, tenant)
    run_id = start(worker, client, tenant, spec({
        "id": "each", "type": "foreach", "items": {"$ref": "input.value"}, "max_items": 2, "concurrency": 2,
        "body": {"start": "sub", "steps": [
            call("sub", child_id, timeout=3, on_timeout="continue", timeout_next="late",
                 input={"value": {"$ref": "loop.each.item"}}),
            echo("late", "gave up"),
        ]},
    }), [1, 2])
    run = _finished(worker, tenant, run_id, "completed")
    assert json.loads(run["output"]) == ["gave up", "gave up"]
    assert [c["status"] for c in children(worker, tenant, run_id)] == ["failed", "failed"]


def test_cancelling_the_parent_interrupts_a_long_wait_for_the_child(worker, client, tenant, defs):
    child_id = _gate_child(worker, tenant, timeout="P30D")
    run_id = start(worker, client, tenant, spec(call("sub", child_id, timeout="P30D")))
    child = _only_child(worker, tenant, run_id)
    wait_event(worker.engine, child["id"], "step:gate:waiting")
    worker.event_log.append(tenant, run_id, "cancel", "cancel_requested", {"requested_by": "alice"})
    client.cancel_workflow(str(run_id), cancel_children=True)
    worker.run_store.cancel_run_tree(tenant, run_id)

    def stopped():
        statuses = [w.status for w in client.list_workflows(workflow_id_prefix=str(run_id))]
        statuses += [w.status for w in client.list_workflows(workflow_id_prefix=child["id"])]
        return statuses and all(s in ("CANCELLED", "SUCCESS", "ERROR") for s in statuses) or None

    wait_for(stopped, timeout=30, what="the parent and child workflows to stop")
    assert data(worker, run_id, "end")["error_code"] == "run_cancelled"


def test_a_child_that_ended_first_wins_over_its_deadline(worker, client, tenant, defs):
    """The deadline's two writes, run against a child that has already ended: nothing changes it."""
    child_id, _ = publish(worker, tenant, leaf())
    run_id = start(worker, client, tenant, spec(call("sub", child_id)), "hi")
    _finished(worker, tenant, run_id, "completed")
    child = _only_child(worker, tenant, run_id)
    asked = asyncio.run(workflow_run.child_expire_step(tenant, child["id"]))
    assert asked["ended"]["status"] == "completed" and json.loads(asked["ended"]["output"]) == "hi"
    closed = asyncio.run(workflow_run.child_close_step(tenant, child["id"]))
    assert closed["ended"]["status"] == "completed" and closed["needs_attention"] is False
    assert CANCEL_EVENT_KEY not in keys(worker, child["id"])
    assert worker.run_store.get_run(tenant, uuid.UUID(child["id"]))["status"] == "completed"
