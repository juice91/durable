"""Deadlines of waiting steps and of runs, on the in-process worker: every `on_timeout` action, the race with a
person's decision, reminders, and the rule that a wait never outlives the run's own deadline."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from eap_run_store import ApprovalStore, AuditStore
from worker_tests.conftest import APP_VERSION, event_rows, wait_for, wait_terminal
from worker_tests.workflow_run_helpers import (
    cleanup_definitions,
    decide,
    enqueue_workflow_run,
    publish_workflow,
    wait_event,
)

FORM = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
DAY = 86400


@pytest.fixture
def defs(worker, tenant):
    yield
    cleanup_definitions(worker.engine, tenant)


def _spec(*steps, start=None, limits=None):
    spec = {"name": "Waits", "input_schema": {"type": "object"}, "start": start or steps[0]["id"], "steps": list(steps)}
    if limits:
        spec["limits"] = limits
    return spec


def _gate(step_id="gate", kind="approval", **fields):
    if not {"timeout", "timeout_hours", "deadline"} & set(fields):
        fields["timeout"] = 2
    extra = {"resume_schema": FORM} if kind == "input" else {}
    return {"id": step_id, "type": kind, "prompt": "ok?", **extra, **fields}


def _now(step_id, **extra):
    return {"id": step_id, "type": "tool", "tool_id": "clock.now", "input": {}, **extra}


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


def _iso(seconds_ahead: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds_ahead)).isoformat()


def _approval_row(worker, tenant, run_id, step_id="gate"):
    return ApprovalStore(worker.engine).get(tenant, str(run_id), "step", step_id)


def _system_audit(worker, tenant, run_id):
    rows, _ = AuditStore(worker.engine).list(tenant, actor="system:timeout")
    return [r for r in rows if r["run_id"] == str(run_id)]


def _completed(worker, tenant, run_id):
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    return _events(worker, run_id)


def _failed(worker, tenant, run_id, code):
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "failed", run
    events = _events(worker, run_id)
    assert events["end"][1]["error_code"] == code, events["end"]
    return events


# ------------------------------------------------------------------ long deadlines


@pytest.mark.parametrize("kind", ["approval", "input"])
def test_a_long_timeout_records_its_absolute_deadline(worker, client, tenant, defs, kind):
    started = time.time()
    run_id = _start(worker, client, tenant, _spec(_gate(kind=kind, timeout="P90D")))
    waiting = wait_event(worker.engine, run_id, "step:gate:waiting")["data"]
    assert started + 90 * DAY <= _at(waiting["deadline"]) <= time.time() + 90 * DAY
    assert "deadline_reason" not in waiting and "on_timeout" not in waiting
    assert _approval_row(worker, tenant, run_id)["deadline"] == datetime.fromisoformat(waiting["deadline"])
    run_deadline = _at(_events(worker, run_id)["start"][1]["deadline"])
    assert run_deadline >= started + (14 + 90) * DAY  # the platform default plus the longest single wait
    decide(worker.event_log, client, tenant_id=tenant, run_id=run_id, step_id="gate", approve=False)
    _failed(worker, tenant, run_id, "approval_rejected")


@pytest.mark.parametrize("fields", [
    {"deadline": {"$ref": "input.at"}}, {"deadline": {"$template": "{{ input.at }}"}},
])
def test_an_absolute_deadline_is_read_from_a_ref_or_template(worker, client, tenant, defs, fields):
    at = _iso(2)
    run_id = _start(worker, client, tenant, _spec(_gate(**fields)), {"at": at})
    events = _failed(worker, tenant, run_id, "approval_timeout")
    assert events["step:gate:waiting"][1]["deadline"] == at
    assert events["step:gate:started"][1]["input"] == {"deadline": at}
    assert events["step:gate:decision"] == ("step_timed_out", {"step_id": "gate"})
    assert time.time() >= _at(at)


def test_a_deadline_already_past_times_out_at_once(worker, client, tenant, defs):
    run_id = _start(worker, client, tenant, _spec(_gate(deadline="2020-01-01T00:00:00Z")))
    _failed(worker, tenant, run_id, "approval_timeout")


@pytest.mark.parametrize(("value", "code"), [
    ({}, "input_ref_missing"), ({"v": "tomorrow"}, "timeout_invalid"), ({"v": "2999-01-01T00:00:00Z"}, "timeout_too_long"),
])
def test_a_deadline_that_cannot_be_used_fails_the_step(worker, client, tenant, defs, value, code):
    run_id = _start(worker, client, tenant, _spec(_gate(deadline={"$ref": "input.v"})), value)
    events = _failed(worker, tenant, run_id, code)
    assert "step:gate:waiting" not in events


def test_a_timeout_from_the_input_is_bounded_to_ninety_days(worker, client, tenant, defs):
    run_id = _start(worker, client, tenant, _spec(_gate(timeout={"$ref": "input.t"})), {"t": "P91D"})
    _failed(worker, tenant, run_id, "timeout_too_long")


# ------------------------------------------------------------------ on_timeout


def test_continue_jumps_to_the_named_step_and_says_it_timed_out(worker, client, tenant, defs):
    spec = _spec(
        _gate(next="normal", on_timeout="continue", timeout_next="late"), _now("normal"), _now("late"),
    )
    run_id = _start(worker, client, tenant, spec)
    events = _completed(worker, tenant, run_id)
    assert events["step:gate:completed"][1]["output"] == {"timed_out": True}
    assert events["step:gate:decision"] == (
        "step_timed_out", {"step_id": "gate", "on_timeout": "continue", "timeout_next": "late"})
    assert "step:late:completed" in events and "step:normal:started" not in events
    waiting = events["step:gate:waiting"][1]
    assert (waiting["on_timeout"], waiting["timeout_next"]) == ("continue", "late")
    assert _approval_row(worker, tenant, run_id)["decision"] == "timed_out"
    assert [r["action"] for r in _system_audit(worker, tenant, run_id)] == ["approval.timeout"]


def test_continue_is_not_taken_when_a_person_decides(worker, client, tenant, defs):
    spec = _spec(
        _gate(next="normal", on_timeout="continue", timeout_next="late", timeout=60), _now("normal"), _now("late"),
    )
    run_id = _start(worker, client, tenant, spec)
    wait_event(worker.engine, run_id, "step:gate:waiting")
    decide(worker.event_log, client, tenant_id=tenant, run_id=run_id, step_id="gate")
    events = _completed(worker, tenant, run_id)
    assert "step:normal:completed" in events and "step:late:started" not in events
    assert _system_audit(worker, tenant, run_id) == []


def test_approve_on_timeout_decides_as_the_system_and_is_audited(worker, client, tenant, defs):
    run_id = _start(worker, client, tenant, _spec(_gate(on_timeout="approve", next="after"), _now("after")))
    events = _completed(worker, tenant, run_id)
    assert events["step:gate:completed"][1]["output"] == {
        "approved": True, "decided_by": "system:timeout", "comment": None, "timed_out": True,
    }
    assert events["step:gate:decision"] == (
        "step_approved", {"step_id": "gate", "decided_by": "system:timeout", "comment": None, "timed_out": True})
    row = _approval_row(worker, tenant, run_id)
    assert (row["decision"], row["decided_by"]) == ("approved", "system:timeout")
    [audit] = _system_audit(worker, tenant, run_id)
    assert audit["action"] == "approval.timeout" and audit["actor_kind"] == "system"
    assert audit["detail"] == {"step_id": "gate", "decision": "approve"}
    assert "step:after:completed" in events


def test_reject_on_timeout_fails_like_a_rejection(worker, client, tenant, defs):
    run_id = _start(worker, client, tenant, _spec(_gate(on_timeout="reject")))
    events = _failed(worker, tenant, run_id, "approval_rejected")
    assert events["step:gate:decision"][0] == "step_rejected"
    assert events["step:gate:decision"][1]["decided_by"] == "system:timeout"
    row = _approval_row(worker, tenant, run_id)
    assert (row["decision"], row["decided_by"]) == ("denied", "system:timeout")
    assert [r["detail"]["decision"] for r in _system_audit(worker, tenant, run_id)] == ["reject"]


def test_default_on_timeout_submits_the_default_data(worker, client, tenant, defs):
    spec = _spec(
        _gate("ask", "input", on_timeout="default", default_data={"city": "Oslo"}, next="after"),
        _now("after"),
    )
    run_id = _start(worker, client, tenant, spec)
    events = _completed(worker, tenant, run_id)
    assert events["step:ask:completed"][1]["output"] == {
        "data": {"city": "Oslo"}, "decided_by": "system:timeout", "comment": None, "timed_out": True,
    }
    kind, data = events["step:ask:decision"]
    assert kind == "step_approved" and data["resume_data"] == {"city": "Oslo"}
    assert [r["detail"]["decision"] for r in _system_audit(worker, tenant, run_id)] == ["default"]


# ------------------------------------------------------------------ exactly once


@pytest.mark.parametrize(("fields", "approve", "code"), [
    ({"on_timeout": "approve"}, False, "approval_rejected"),
    ({"on_timeout": "reject"}, True, None),
    ({"on_timeout": "continue", "timeout_next": "after"}, False, "approval_rejected"),
    ({}, True, None),
])
def test_a_person_who_writes_first_wins_every_action(worker, client, tenant, defs, fields, approve, code):
    """The decision is recorded but its wake-up is lost, so the worker reaches the deadline: it must find the
    person's decision and follow it."""
    run_id = _start(worker, client, tenant, _spec(_gate(timeout=8, next="after", **fields), _now("after")))
    wait_event(worker.engine, run_id, "step:gate:waiting")
    event_type = "step_approved" if approve else "step_rejected"
    outcome, _ = worker.event_log.append_step_decision(
        tenant, run_id, "gate", event_type, {"step_id": "gate", "decided_by": "alice"})
    assert outcome == "created"
    run = wait_terminal(worker.run_store, tenant, run_id)
    events = _events(worker, run_id)
    assert events["step:gate:decision"][1]["decided_by"] == "alice"
    assert (run["status"] == "completed") == (code is None)
    if code:
        assert events["end"][1]["error_code"] == code
    assert _system_audit(worker, tenant, run_id) == []


def test_a_person_who_comes_after_the_timeout_is_told_it_is_decided(worker, client, tenant, defs):
    run_id = _start(worker, client, tenant, _spec(_gate(on_timeout="approve")))
    _completed(worker, tenant, run_id)
    assert decide(worker.event_log, client, tenant_id=tenant, run_id=run_id, step_id="gate", approve=False) == "exists"


# ------------------------------------------------------------------ reminders


def test_a_reminder_is_recorded_once_before_the_deadline(worker, client, tenant, defs):
    # Due 1 s after the start, with a minute of slack before the deadline for a loaded runner.
    run_id = _start(worker, client, tenant, _spec(_gate(timeout=60, remind_before=59)))
    waiting = wait_event(worker.engine, run_id, "step:gate:waiting")["data"]
    assert _at(waiting["deadline"]) - _at(waiting["remind_at"]) == pytest.approx(59, abs=0.01)
    reminder = wait_event(worker.engine, run_id, "step:gate:reminder")
    assert reminder["type"] == "step_reminder"
    assert reminder["data"] == {"step_id": "gate", "deadline": waiting["deadline"]}
    assert time.time() >= _at(waiting["remind_at"])
    assert _approval_row(worker, tenant, run_id)["reminded_at"] is not None
    decide(worker.event_log, client, tenant_id=tenant, run_id=run_id, step_id="gate")
    _completed(worker, tenant, run_id)
    keys = [k for _, k, _, _ in event_rows(worker.engine, run_id)]
    assert keys.index("step:gate:reminder") < keys.index("step:gate:decision")
    assert keys.count("step:gate:reminder") == 1


def test_a_wait_shorter_than_remind_before_reminds_at_once(worker, client, tenant, defs):
    spec = _spec(_gate(deadline={"$ref": "input.at"}, remind_before="P1D"))
    run_id = _start(worker, client, tenant, spec, {"at": _iso(600)})
    wait_event(worker.engine, run_id, "step:gate:reminder", timeout=30)
    decide(worker.event_log, client, tenant_id=tenant, run_id=run_id, step_id="gate")
    _completed(worker, tenant, run_id)


def test_no_reminder_when_a_person_decides_first(worker, client, tenant, defs):
    run_id = _start(worker, client, tenant, _spec(_gate(timeout=600, remind_before=1)))
    wait_event(worker.engine, run_id, "step:gate:waiting")
    decide(worker.event_log, client, tenant_id=tenant, run_id=run_id, step_id="gate")
    assert "step:gate:reminder" not in _completed(worker, tenant, run_id)


# ------------------------------------------------------------------ the run deadline


@pytest.mark.parametrize("fields", [{}, {"on_timeout": "approve"}, {"on_timeout": "continue", "timeout_next": "after"}])
def test_a_wait_never_outlives_the_run_deadline(worker, client, tenant, defs, fields):
    spec = _spec(_gate(timeout="P7D", next="after", **fields), _now("after"), limits={"max_run_duration": 10})
    run_id = _start(worker, client, tenant, spec)
    events = _failed(worker, tenant, run_id, "workflow_deadline_exceeded")
    waiting = events["step:gate:waiting"][1]
    assert waiting["deadline_reason"] == "run" and waiting["deadline"] == events["start"][1]["deadline"]
    assert events["step:gate:decision"] == ("step_timed_out", {"step_id": "gate", "reason": "run_deadline"})
    assert events["end"][1]["step_id"] == "gate" and "step:after:started" not in events
    assert _approval_row(worker, tenant, run_id)["decision"] == "timed_out"


def test_the_spec_run_deadline_replaces_the_platform_default(worker, client, tenant, defs, monkeypatch):
    monkeypatch.setenv("EAP_WORKFLOW_MAX_RUN_SECONDS", "1")  # read once, at run start
    spec = _spec(
        {"id": "nap", "type": "sleep", "duration": 2, "next": "after"}, _now("after"),
        limits={"max_run_duration": "PT1H"},
    )
    started = time.time()
    run_id = _start(worker, client, tenant, spec)
    events = _completed(worker, tenant, run_id)
    assert started + 3600 <= _at(events["start"][1]["deadline"]) <= time.time() + 3600


def test_a_later_setting_does_not_move_a_running_runs_deadline(worker, client, tenant, defs, monkeypatch):
    run_id = _start(worker, client, tenant, _spec(_gate(timeout=60, next="after"), _now("after")))
    wait_event(worker.engine, run_id, "step:gate:waiting")
    monkeypatch.setenv("EAP_WORKFLOW_MAX_RUN_SECONDS", "1")
    time.sleep(1.5)
    decide(worker.event_log, client, tenant_id=tenant, run_id=run_id, step_id="gate")
    _completed(worker, tenant, run_id)


def test_a_sleep_past_the_spec_run_deadline_fails_at_once(worker, client, tenant, defs):
    spec = _spec({"id": "nap", "type": "sleep", "duration": 3600}, limits={"max_run_duration": 60})
    run_id = _start(worker, client, tenant, spec)
    _failed(worker, tenant, run_id, "workflow_deadline_exceeded")


def test_the_run_deadline_stops_a_loop_that_sleeps_on_and_on(worker, client, tenant, defs):
    spec = _spec(
        {"id": "again", "type": "loop", "max_iterations": 20, "on_max_iterations": "exit",
         "until": {"op": "eq", "left": 1, "right": 2},
         "body": {"start": "nap", "steps": [{"id": "nap", "type": "sleep", "duration": 1}]}},
        limits={"max_run_duration": 3},
    )
    run_id = _start(worker, client, tenant, spec)
    _failed(worker, tenant, run_id, "workflow_deadline_exceeded")


def test_timeouts_work_in_parallel_branches(worker, client, tenant, defs):
    spec = _spec(
        {"id": "both", "type": "parallel", "branches": ["a", "b"], "join": "after"},
        _gate("a", timeout=1, next="after", on_timeout="continue", timeout_next="late"),
        _gate("b", "input", timeout=1, next="after", on_timeout="default", default_data={"city": "Oslo"}),
        _now("late", next="after"), _now("after"),
    )
    run_id = _start(worker, client, tenant, spec)
    events = _completed(worker, tenant, run_id)
    assert {"step:late:completed", "step:after:completed"} <= set(events)
    assert events["step:b:completed"][1]["output"]["data"] == {"city": "Oslo"}


@pytest.mark.parametrize("shape", ["top", "parallel"])
def test_cancel_interrupts_a_long_wait(worker, client, tenant, defs, shape):
    if shape == "top":
        spec, keys = _spec(_gate(timeout="P90D", on_timeout="approve", next="after"), _now("after")), ["gate"]
    else:
        spec = _spec(
            {"id": "both", "type": "parallel", "branches": ["a", "b"], "join": "after"},
            _gate("a", timeout="P90D", next="after"), _gate("b", timeout="P90D", next="after"), _now("after"),
        )
        keys = ["a", "b"]
    run_id = _start(worker, client, tenant, spec)
    for key in keys:
        wait_event(worker.engine, run_id, f"step:{key}:waiting")
    worker.event_log.append(tenant, run_id, "cancel", "cancel_requested", {"requested_by": "alice"})
    client.cancel_workflow(str(run_id), cancel_children=True)
    worker.run_store.cancel_run_tree(tenant, run_id)

    def stopped():
        statuses = [w.status for w in client.list_workflows(workflow_id_prefix=str(run_id))]
        return statuses and all(s in ("CANCELLED", "SUCCESS", "ERROR") for s in statuses) or None

    wait_for(stopped, timeout=30, what="the run's workflows to stop")
    events = _events(worker, run_id)
    assert events["end"][1]["error_code"] == "run_cancelled" and "step:after:started" not in events
    assert ApprovalStore(worker.engine).list(tenant)[0] == []


def test_a_timeout_hours_step_records_what_it_always_did(worker, client, tenant, defs, monkeypatch):
    monkeypatch.setenv("EAP_WORKFLOW_HOUR_SECONDS", "1")
    run_id = _start(worker, client, tenant, _spec(_gate(timeout_hours=2)))
    events = _failed(worker, tenant, run_id, "approval_timeout")
    waiting = events["step:gate:waiting"][1]
    assert set(waiting) == {"step_id", "prompt", "timeout_hours", "workflow_id", "deadline"}
    assert events["step:gate:started"][1] == {"step_id": "gate", "step_type": "approval"}
    assert events["step:gate:decision"] == ("step_timed_out", {"step_id": "gate"})
