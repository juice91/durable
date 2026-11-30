"""A durable `sleep` step across killed workers, whole-system.

The API runs in its own process, workers are real `python -m eap_worker` processes. The wake-up time is
fixed when the step starts, so a worker killed mid-sleep (crash hook or SIGKILL / SIGTERM) and replaced
waits only for the rest: the run wakes at the original time, not a whole duration after the restart.

The duration is 24 s and each kill comes at least 12 s into it. Waking from zero would then be more than
12 s late, so the 10 s tolerance (for a loaded runner's worker start-up) cannot hide it."""

from __future__ import annotations

import signal
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest

from conftest import Harness, wait_for
from test_workflow_crash import WF_ENV, recover, start_run

DURATION = 24
SLEPT_BEFORE_KILL = 12  # seconds of the sleep that have passed when the worker dies
TOLERANCE = 10.0


def spec(*steps: dict[str, Any]) -> dict[str, Any]:
    return {"name": "Nap", "input_schema": {"type": "object"}, "start": steps[0]["id"], "steps": list(steps)}


TICKET = {"id": "t", "type": "tool", "tool_id": "tickets.create", "input": {"title": "Woke", "body": "B"}}


def nap(step_id: str = "nap", **extra: Any) -> dict[str, Any]:
    return {"id": step_id, "type": "sleep", "duration": DURATION, **extra}


def _at(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


@pytest.fixture
def wf(harness: Harness) -> Harness:
    harness.start_api(extra_env=WF_ENV)
    return harness


def _wake_at(h: Harness, run_id: str, key: str = "step:nap:sleeping") -> float:
    return _at(h.wait_event(run_id, key).data["wake_at"])


def _wait_until_into_sleep(wake_at: float) -> None:
    wait_for(
        lambda: time.time() >= wake_at - DURATION + SLEPT_BEFORE_KILL, timeout=DURATION,
        what="the middle of the sleep",
    )


def _assert_woke_on_time(h: Harness, run_id: str, wake_at: float, step: str = "nap", prefix: str = "") -> float:
    run = h.wait_completed(run_id)
    assert run["status"] == "completed"
    events = {e.event_key: e for e in h.events(run_id)}
    output = events[f"{prefix}step:{step}:completed"].data["output"]
    assert _at(output["wake_at"]) == wake_at  # the same time as before the kill
    late = _at(output["woke_at"]) - wake_at
    assert 0 <= late < TOLERANCE, (late, h.worker_logs())
    seqs = [e.seq for e in h.events(run_id)]
    assert seqs == list(range(len(seqs)))
    return late


@pytest.mark.parametrize("how", ["crash_point", "sigkill", "sigterm"])
def test_a_worker_lost_mid_sleep_wakes_at_the_original_time(
    wf: Harness, report: Callable[[str], None], how: str
) -> None:
    h = wf
    workflow_id = h.create_published_workflow(spec(nap(next="t"), TICKET))
    first = h.start_worker(
        "worker1", extra_env=WF_ENV,
        **({"crash_at": "workflow_sleeping", "event_key": "step:nap:sleeping"} if how == "crash_point" else {}),
    )
    run_id = start_run(h, workflow_id, {})
    wake_at = _wake_at(h, run_id)
    shown = h.client.get(f"/api/v1/runs/{run_id}", headers=h.headers).json()
    assert shown["display_status"] == "sleeping" and _at(shown["wake_at"]) == wake_at
    if how == "crash_point":  # dies as the wait begins; the rest of the sleep passes with no worker
        assert first.wait_exit() == 137, first.log()[-4000:]
        _wait_until_into_sleep(wake_at)
    else:
        _wait_until_into_sleep(wake_at)
        if how == "sigkill":
            first.kill()
        else:
            first.proc.send_signal(signal.SIGTERM)  # a deploy: DBOS.destroy() cancels the waiting task
            first.wait_exit(timeout=30)
    assert h.run_row(run_id)["status"] == "running" and h.ticket_calls(run_id) == 0

    recover(h)
    late = _assert_woke_on_time(h, run_id, wake_at)
    assert h.ticket_calls(run_id) == 1
    names = [name for _, name in h.dbos_steps(run_id)]
    assert names.count("eap.workflow_sleep_begin") == 1 and names.count("eap.workflow_sleep_wait") == 1
    report(f"sleep {how}: woke {late:.1f}s after the original wake-up time, one ticket")


def test_a_wake_up_that_passed_while_no_worker_ran_continues_at_once(wf: Harness) -> None:
    h = wf
    workflow_id = h.create_published_workflow(spec({"id": "nap", "type": "sleep", "duration": 5}))
    first = h.start_worker("worker1", crash_at="workflow_sleeping", event_key="step:nap:sleeping", extra_env=WF_ENV)
    run_id = start_run(h, workflow_id, {})
    assert first.wait_exit() == 137
    wake_at = _wake_at(h, run_id)
    wait_for(lambda: time.time() > wake_at + 2, timeout=30, what="the wake-up to pass")
    recover(h)
    run = h.wait_completed(run_id, timeout=60)
    assert run["status"] == "completed"


def test_sleeps_in_parallel_branches_and_foreach_items_survive_a_restart(
    wf: Harness, report: Callable[[str], None]
) -> None:
    h = wf
    workflow_id = h.create_published_workflow(spec(
        {"id": "both", "type": "parallel", "branches": ["a", "b"], "join": "each"},
        nap("a", next="each"), nap("b", next="each"),
        {"id": "each", "type": "foreach", "items": {"$ref": "input.items"}, "max_items": 2, "concurrency": 2,
         "body": {"start": "nap", "steps": [nap()]}},
    ))
    first = h.start_worker("worker1", extra_env=WF_ENV)
    run_id = start_run(h, workflow_id, {"items": [1, 2]})
    wake_a, wake_b = _wake_at(h, run_id, "step:a:sleeping"), _wake_at(h, run_id, "step:b:sleeping")
    _wait_until_into_sleep(wake_a)
    first.proc.send_signal(signal.SIGTERM)
    first.wait_exit(timeout=30)
    assert "DBOSUnexpectedStepError" not in first.log()
    recover(h)
    items = [_wake_at(h, run_id, f"loop:each.{i}:step:nap:sleeping") for i in (0, 1)]
    run = h.wait_completed(run_id, timeout=150)
    assert run["status"] == "completed"
    events = {e.event_key: e for e in h.events(run_id)}
    for step, wake_at in (("a", wake_a), ("b", wake_b)):
        assert 0 <= _at(events[f"step:{step}:completed"].data["output"]["woke_at"]) - wake_at < TOLERANCE
    for i, wake_at in enumerate(items):
        woke = _at(events[f"loop:each.{i}:step:nap:completed"].data["output"]["woke_at"])
        assert 0 <= woke - wake_at < TOLERANCE
    report("sleep in parallel branches and foreach items: woke on time across a SIGTERM")


def test_cancel_over_the_api_ends_a_sleeping_run(wf: Harness) -> None:
    h = wf
    workflow_id = h.create_published_workflow(spec({"id": "nap", "type": "sleep", "duration": "P3D", "next": "t"}, TICKET))
    h.start_worker("worker1", extra_env=WF_ENV)
    run_id = start_run(h, workflow_id, {})
    _wake_at(h, run_id)
    r = h.client.post(f"/api/v1/runs/{run_id}/cancel", headers=h.headers)
    assert r.status_code == 202, r.text
    assert r.json()["error_code"] == "run_cancelled" and r.json()["display_status"] == "failed"
    assert [w[0] for w in h.workflows(run_id)] == ["CANCELLED"]
    assert h.ticket_calls(run_id) == 0
    shown = h.client.get(f"/api/v1/runs/{run_id}", headers=h.headers).json()
    assert shown["wake_at"] is None
