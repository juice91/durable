"""Waiting steps with a deadline across killed workers, whole-system.

The API runs in its own process, workers are real `python -m eap_worker` processes. The deadline (and the time of a
reminder) is fixed when the step starts and recorded, so a worker killed before it, after it or while writing what
happens there changes nothing: the same absolute deadline, one decision, one reminder, one audit row."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from conftest import Harness, wait_for
from test_workflow_crash import WF_ENV, recover, start_run

WAIT = 25  # seconds: long enough that a loaded runner starts the first worker's step well before it ends
TICKET = {"id": "t", "type": "tool", "tool_id": "tickets.create", "input": {"title": "Decided", "body": "B"}}
LATE = {"id": "late", "type": "tool", "tool_id": "clock.now", "input": {}}


def spec(**gate: Any) -> dict[str, Any]:
    step = {"id": "gate", "type": "approval", "prompt": "Ship?", "timeout": WAIT, "next": "t", **gate}
    steps = [step, TICKET] + ([LATE] if step.get("timeout_next") == "late" else [])
    return {"name": "Gate", "input_schema": {"type": "object"}, "start": "gate", "steps": steps}


def _at(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


@pytest.fixture
def wf(harness: Harness) -> Harness:
    harness.start_api(extra_env=WF_ENV)
    return harness


def _start(h: Harness, definition: dict[str, Any], **worker: Any):
    workflow_id = h.create_published_workflow(definition)
    first = h.start_worker("worker1", extra_env=WF_ENV, **worker)
    return first, start_run(h, workflow_id, {})


def _deadline(h: Harness, run_id: str) -> float:
    return _at(h.wait_event(run_id, "step:gate:waiting").data["deadline"])


def _past(deadline: float) -> None:
    wait_for(lambda: time.time() > deadline + 1, timeout=WAIT + 30, what="the deadline to pass")


def _events(h: Harness, run_id: str) -> dict[str, Any]:
    events = h.events(run_id)
    assert [e.seq for e in events] == list(range(len(events)))
    assert len({e.event_key for e in events}) == len(events)
    return {e.event_key: e for e in events}


def _audit_rows(h: Harness, run_id: str) -> int:
    return h.sql(
        "SELECT count(*) FROM audit_log WHERE tenant_id = :t AND run_id = :r AND actor_subject = 'system:timeout'",
        t=h.tenant, r=run_id,
    )[0][0]


def test_killed_before_the_deadline_it_still_times_out_at_the_original_time(
    wf: Harness, report: Callable[[str], None]
) -> None:
    h = wf
    first, run_id = _start(h, spec(on_timeout="approve"), crash_at="workflow_waiting", event_key="step:gate:waiting")
    assert first.wait_exit() == 137, first.log()[-4000:]
    deadline = _deadline(h, run_id)
    assert time.time() < deadline
    recover(h)
    assert h.wait_completed(run_id, timeout=120)["status"] == "completed"
    events = _events(h, run_id)
    assert _at(events["step:gate:waiting"].data["deadline"]) == deadline
    decided = events["step:gate:decision"]
    assert decided.type == "step_approved" and decided.data["decided_by"] == "system:timeout"
    late = decided.ts.timestamp() - deadline
    assert -1 <= late < 15, (late, h.worker_logs())  # a fresh WAIT after the restart would be far later
    assert h.ticket_calls(run_id) == 1 and _audit_rows(h, run_id) == 1
    report(f"deadline: killed before it, approved {late:.1f}s after the recorded deadline, once")


@pytest.mark.parametrize(("gate", "decision", "status"), [
    ({"on_timeout": "approve"}, "step_approved", "completed"),
    ({"on_timeout": "reject"}, "step_rejected", "failed"),
    ({"on_timeout": "continue", "timeout_next": "late"}, "step_timed_out", "completed"),
    ({}, "step_timed_out", "failed"),
])
def test_a_deadline_that_passed_while_no_worker_ran_is_applied_once(
    wf: Harness, gate: dict[str, Any], decision: str, status: str
) -> None:
    h = wf
    first, run_id = _start(h, spec(**gate), crash_at="workflow_waiting", event_key="step:gate:waiting")
    assert first.wait_exit() == 137
    _past(_deadline(h, run_id))
    assert "step:gate:decision" not in _events(h, run_id)
    recover(h)
    wait_for(lambda: h.run_row(run_id)["status"] != "running", timeout=60, what="the run to end")
    assert h.run_row(run_id)["status"] == status, h.worker_logs()
    events = _events(h, run_id)
    assert events["step:gate:decision"].type == decision
    assert h.ticket_calls(run_id) == (1 if gate.get("on_timeout") == "approve" else 0)
    assert _audit_rows(h, run_id) == (1 if gate else 0)


def test_a_person_who_decided_while_no_worker_ran_wins_after_the_deadline(wf: Harness) -> None:
    h = wf
    first, run_id = _start(
        h, spec(on_timeout="reject"), crash_at="workflow_waiting", event_key="step:gate:waiting"
    )
    assert first.wait_exit() == 137
    r = h.decide(run_id, "gate", "approve")
    assert r.status_code == 200, r.text
    _past(_deadline(h, run_id))
    recover(h)
    assert h.wait_completed(run_id, timeout=60)["status"] == "completed"
    assert _events(h, run_id)["step:gate:decision"].data["decided_by"] != "system:timeout"
    assert h.ticket_calls(run_id) == 1 and _audit_rows(h, run_id) == 0


def test_killed_right_after_writing_the_timeout_decision_it_is_not_written_again(wf: Harness) -> None:
    h = wf
    definition = {**spec(on_timeout="approve", timeout=3)}
    first, run_id = _start(h, definition, crash_at="after_event_write", event_key="step:gate:decision")
    assert first.wait_exit(timeout=90) == 137, first.log()[-4000:]
    assert h.ticket_calls(run_id) == 0
    recover(h)
    assert h.wait_completed(run_id, timeout=60)["status"] == "completed"
    assert _events(h, run_id)["step:gate:decision"].type == "step_approved"
    assert h.ticket_calls(run_id) == 1 and _audit_rows(h, run_id) == 1
    late = h.client.post(f"/api/v1/workflows/runs/{run_id}/steps/gate/reject", headers=h.headers, json={})
    assert late.status_code == 409, late.text


def test_killed_right_after_the_reminder_it_reminds_once(wf: Harness) -> None:
    h = wf
    definition = spec(timeout=120, remind_before=118)  # due 2 s after the start
    first, run_id = _start(h, definition, crash_at="after_event_write", event_key="step:gate:reminder")
    assert first.wait_exit(timeout=90) == 137, first.log()[-4000:]
    reminded = h.wait_event(run_id, "step:gate:reminder")
    recover(h)
    time.sleep(3)  # several poll rounds of the recovered wait
    assert h.decide(run_id, "gate", "approve").status_code == 200
    assert h.wait_completed(run_id, timeout=60)["status"] == "completed"
    events = _events(h, run_id)  # asserts unique keys: one reminder
    assert events["step:gate:reminder"].ts == reminded.ts
    names = [name for _, name in h.dbos_steps(run_id)]
    assert names.count("eap.workflow_approval_reminder") == 1


# ------------------------------------------------------------------ a sub-workflow step's deadline


def _calling(h: Harness) -> dict[str, Any]:
    """A parent that gives a child, which waits for a person, `WAIT` seconds."""
    child = h.create_published_workflow({
        "name": "Child", "input_schema": {"type": "object"}, "start": "hold",
        "steps": [{"id": "hold", "type": "approval", "prompt": "ok?", "timeout": 600}],
    })
    return {
        "name": "Parent", "input_schema": {"type": "object"}, "start": "sub",
        "steps": [
            {"id": "sub", "type": "workflow", "workflow_id": child, "timeout": WAIT, "on_timeout": "continue",
             "timeout_next": "t", "next": None},
            TICKET,
        ],
    }


@pytest.mark.parametrize("crash_at", ["before_deadline", "after_child_expire"])
def test_a_sub_workflow_deadline_survives_a_killed_worker(wf: Harness, crash_at: str) -> None:
    h = wf
    definition = _calling(h)
    worker = (
        {"crash_at": "after_event_write", "event_key": "step:sub:deadline"} if crash_at == "before_deadline"
        else {"crash_at": "after_child_expire"}
    )
    first, run_id = _start(h, definition, **worker)
    deadline = _at(h.wait_event(run_id, "step:sub:deadline").data["deadline"])
    assert first.wait_exit(timeout=WAIT + 60) == 137, first.log()[-4000:]
    if crash_at == "before_deadline":
        _past(deadline)
    recover(h)
    assert h.wait_completed(run_id, timeout=120)["status"] == "completed", h.worker_logs()
    events = _events(h, run_id)
    assert _at(events["step:sub:deadline"].data["deadline"]) == deadline
    assert events["step:sub:completed"].data["output"] == {"timed_out": True}
    (child,) = h.child_runs(run_id)
    assert child[2] == "failed"
    child_events = _events(h, child[0])
    assert child_events["end"].data["error_code"] == "run_cancelled"
    assert h.ticket_calls(run_id) == 1
