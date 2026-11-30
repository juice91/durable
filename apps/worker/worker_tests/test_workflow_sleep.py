"""The `sleep` step on the in-process worker: a durable wait for a duration or until a timestamp, inside
parallel branches and loop bodies, interrupted by a cancel."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from eap_worker import workflow_run
from worker_tests.conftest import APP_VERSION, event_rows, wait_for, wait_terminal
from worker_tests.test_conversation import step_names
from worker_tests.workflow_run_helpers import (
    cleanup_definitions,
    enqueue_workflow_run,
    publish_workflow,
    wait_event,
)


@pytest.fixture
def defs(worker, tenant):
    yield
    cleanup_definitions(worker.engine, tenant)


def _spec(*steps, start=None):
    return {
        "name": "Nap",
        "input_schema": {"type": "object"},
        "start": start or steps[0]["id"],
        "steps": list(steps),
    }


def _sleep(step_id="nap", **fields):
    return {"id": step_id, "type": "sleep", **fields}


NOW_STEP = {"id": "after", "type": "tool", "tool_id": "clock.now", "input": {}}


def _start(worker, client, tenant, spec, input_value=None):
    workflow_id, version_id = publish_workflow(worker.engine, tenant, spec)
    return enqueue_workflow_run(
        client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id, version_id=version_id,
        input_value=input_value or {}, app_version=APP_VERSION,
    )


def _events(worker, run_id):
    return {key: (kind, data) for _, key, kind, data in event_rows(worker.engine, run_id)}


def _at(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def _ahead(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def test_a_duration_sleep_waits_then_continues(worker, worker_settings, client, tenant, defs):
    started = time.time()
    run_id = _start(worker, client, tenant, _spec(_sleep(duration="PT2S", next="after"), NOW_STEP))
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    events = _events(worker, run_id)
    keys = [k for _, k, _, _ in event_rows(worker.engine, run_id)]
    assert keys == [
        "start", "step:nap:started", "step:nap:sleeping", "step:nap:completed",
        "step:after:started", "step:after:completed", "end",
    ]
    assert events["step:nap:started"][1] == {"step_id": "nap", "step_type": "sleep", "input": {"duration": "PT2S"}}
    kind, sleeping = events["step:nap:sleeping"]
    assert kind == "step_sleeping" and sleeping["step_id"] == "nap"
    output = events["step:nap:completed"][1]["output"]
    assert output["wake_at"] == sleeping["wake_at"]
    assert started + 2 <= _at(output["wake_at"]) <= _at(output["woke_at"])
    assert step_names(worker_settings.dbos_system_schema, run_id).count("eap.workflow_sleep_wait") == 1


def test_a_sleeping_run_shows_sleeping_with_its_wake_up_time(worker, client, tenant, defs):
    run_id = _start(worker, client, tenant, _spec(_sleep(duration=3600)))
    sleeping = wait_event(worker.engine, run_id, "step:nap:sleeping")
    run = worker.run_store.get_run(tenant, run_id)
    assert run["status"] == "running" and run["display_status"] == "sleeping"
    assert run["wake_at"] == datetime.fromisoformat(sleeping["data"]["wake_at"])
    _cancel(worker, client, tenant, run_id)


def test_an_until_in_the_past_continues_at_once(worker, client, tenant, defs):
    run_id = _start(worker, client, tenant, _spec(_sleep(until="2020-01-01T00:00:00Z", next="after"), NOW_STEP))
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=30)
    assert run["status"] == "completed", run["error"]
    assert _events(worker, run_id)["step:nap:completed"][1]["output"]["wake_at"] == "2020-01-01T00:00:00+00:00"


@pytest.mark.parametrize("fields", [
    {"until": {"$ref": "input.at"}}, {"until": {"$template": "{{ input.at }}"}},
])
def test_until_is_read_from_a_ref_or_template(worker, client, tenant, defs, fields):
    at = _ahead(2)
    run_id = _start(worker, client, tenant, _spec(_sleep(**fields)), {"at": at})
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    events = _events(worker, run_id)
    assert events["step:nap:started"][1]["input"] == {"until": at}
    assert _at(events["step:nap:completed"][1]["output"]["woke_at"]) >= _at(at)


@pytest.mark.parametrize(("fields", "value", "code"), [
    ({"until": {"$ref": "input.v"}}, {}, "input_ref_missing"),
    ({"until": {"$ref": "input.v"}}, {"v": "2030-01-01T00:00:00"}, "sleep_invalid"),
    ({"duration": {"$ref": "input.v"}}, {"v": "soon"}, "sleep_invalid"),
    ({"duration": {"$ref": "input.v"}}, {"v": 0}, "sleep_invalid"),
    ({"duration": {"$ref": "input.v"}}, {"v": "P31D"}, "sleep_too_long"),
    ({"until": "2999-01-01T00:00:00Z"}, {}, "sleep_too_long"),
])
def test_a_value_that_cannot_be_slept_fails_the_step(worker, client, tenant, defs, fields, value, code):
    run_id = _start(worker, client, tenant, _spec(_sleep(**fields)), value)
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=30)
    assert run["status"] == "failed"
    events = _events(worker, run_id)
    assert events["step:nap:failed"][1]["error_code"] == code
    assert events["end"][1]["error_code"] == code and events["end"][1]["step_id"] == "nap"
    assert "step:nap:sleeping" not in events


def test_sleep_runs_in_parallel_branches(worker, client, tenant, defs):
    spec = _spec(
        {"id": "both", "type": "parallel", "branches": ["a", "b"], "join": "after"},
        _sleep("a", duration=1), _sleep("b", duration=2), NOW_STEP,
    )
    run_id = _start(worker, client, tenant, spec)
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert {"step:a:sleeping", "step:b:sleeping", "step:a:completed", "step:b:completed"} <= set(_events(worker, run_id))


@pytest.mark.parametrize("loop", [
    {"id": "each", "type": "foreach", "items": {"$ref": "input.times"}, "max_items": 3, "concurrency": 2},
    {"id": "each", "type": "loop", "max_iterations": 2, "on_max_iterations": "exit",
     "until": {"op": "eq", "left": 1, "right": 2}},
])
def test_sleep_runs_in_loop_bodies(worker, client, tenant, defs, loop):
    value = {"$ref": "loop.each.item"} if loop["type"] == "foreach" else None
    body = _sleep(until=value) if value else _sleep(duration=1)
    spec = _spec({**loop, "body": {"start": "nap", "steps": [body]}})
    run_id = _start(worker, client, tenant, spec, {"times": [_ahead(1), _ahead(2)]})
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    events = _events(worker, run_id)
    for i in (0, 1):
        assert events[f"loop:each.{i}:step:nap:sleeping"][1]["scope"]
        assert f"loop:each.{i}:step:nap:completed" in events


def _cancel(worker, client, tenant, run_id) -> None:
    """The API's cancel: the durable request, the DBOS cascade, the guarded terminal write."""
    worker.event_log.append(tenant, run_id, "cancel", "cancel_requested", {"requested_by": "alice"})
    client.cancel_workflow(str(run_id), cancel_children=True)
    worker.run_store.cancel_run_tree(tenant, run_id)


@pytest.fixture
def interrupted(monkeypatch):
    """Records each in-process sleep wait that was interrupted (its coroutine cancelled)."""
    seen: list[float] = []
    lock = threading.Lock()
    real = workflow_run.wait_until

    async def watched(wake_at: float) -> None:
        try:
            await real(wake_at)
        except asyncio.CancelledError:
            with lock:
                seen.append(wake_at)
            raise

    monkeypatch.setattr(workflow_run, "wait_until", watched)
    return seen


@pytest.mark.parametrize("shape", ["top", "parallel", "loop"])
def test_cancel_interrupts_the_sleep_promptly(worker, client, tenant, defs, interrupted, shape):
    if shape == "top":
        spec, keys, waits = _spec(_sleep(duration="P1D", next="after"), NOW_STEP), ["step:nap:sleeping"], 1
    elif shape == "parallel":
        spec = _spec(
            {"id": "both", "type": "parallel", "branches": ["a", "b"], "join": "after"},
            _sleep("a", duration="P1D"), _sleep("b", duration="P1D"), NOW_STEP,
        )
        keys, waits = ["step:a:sleeping", "step:b:sleeping"], 2
    else:
        spec = _spec({"id": "each", "type": "loop", "max_iterations": 2, "until": {"op": "eq", "left": 1, "right": 1},
                      "body": {"start": "nap", "steps": [_sleep(duration="P1D")]}})
        keys, waits = ["loop:each.0:step:nap:sleeping"], 1
    run_id = _start(worker, client, tenant, spec)
    for key in keys:
        wait_event(worker.engine, run_id, key)
    _cancel(worker, client, tenant, run_id)
    wait_for(lambda: len(interrupted) == waits or None, timeout=30, what="the sleep waits to be interrupted")
    run = worker.run_store.get_run(tenant, run_id)
    assert run["status"] == "failed" and run["display_status"] == "failed" and run["wake_at"] is None
    assert "step:after:started" not in _events(worker, run_id)


def test_a_cancel_already_requested_stops_before_sleeping(worker, client, tenant, defs):
    """The cooperative path: the API recorded the request but never cascaded."""
    spec = _spec(_sleep("first", duration=2, next="nap"), _sleep(duration="P1D"))
    run_id = _start(worker, client, tenant, spec)
    wait_event(worker.engine, run_id, "step:first:sleeping")
    worker.event_log.append(tenant, run_id, "cancel", "cancel_requested", {"requested_by": "alice"})
    run = wait_terminal(worker.run_store, tenant, run_id)
    events = _events(worker, run_id)
    assert run["status"] == "failed" and events["end"][1]["error_code"] == "run_cancelled"
    assert "step:nap:sleeping" not in events


def test_a_run_with_a_sleep_may_outlast_the_run_deadline_by_the_sleep_allowance(
    worker, client, tenant, defs, monkeypatch
):
    monkeypatch.setenv("EAP_WORKFLOW_MAX_RUN_SECONDS", "1")  # read once, at run start
    run_id = _start(worker, client, tenant, _spec(_sleep(duration=3, next="after"), NOW_STEP))
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]


def test_a_wake_up_past_the_run_deadline_fails_at_once(worker, client, tenant, defs):
    spec = {**_spec(_sleep(duration=3600)), "limits": {"max_run_duration": 60}}
    run_id = _start(worker, client, tenant, spec)
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=30)
    assert run["status"] == "failed"
    assert _events(worker, run_id)["end"][1]["error_code"] == "workflow_deadline_exceeded"
