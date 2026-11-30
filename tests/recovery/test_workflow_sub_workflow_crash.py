"""A `workflow` step survives killed processes: no crash point ever starts a second child run.

The real API in its own process, real `python -m eap_worker` processes killed by their crash hook, and a fresh worker
with the same executor id that recovers (the harness of test_workflow_crash.py)."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from conftest import Harness, wait_for
from test_workflow_crash import Q_SCHEMA, crash_run, recover, wf  # noqa: F401 - `wf` is the fixture

CHILD_KEYS = ["start", "step:t:started", "step:t:completed", "end"]
PARENT_KEYS = ["start", "step:sub:started", "step:sub:completed", "step:after:started", "step:after:completed", "end"]


def child_spec() -> dict:
    """t (tickets.create, a side effect)."""
    return {
        "name": "Child", "input_schema": Q_SCHEMA, "start": "t",
        "steps": [{"id": "t", "type": "tool", "tool_id": "tickets.create",
                   "input": {"title": "Child ticket", "body": {"$ref": "input.q"}}}],
    }


def parent_spec(child_id: str) -> dict:
    return {
        "name": "Parent", "input_schema": Q_SCHEMA, "start": "sub",
        "steps": [
            {"id": "sub", "type": "workflow", "workflow_id": child_id, "input": {"q": {"$ref": "input.q"}},
             "next": "after"},
            {"id": "after", "type": "tool", "tool_id": "json.query",
             "input": {"data": {"got": {"$ref": "steps.sub.output.ticket_id"}}, "expression": "got"}},
        ],
    }


@pytest.mark.parametrize(
    ("crash_at", "event_key"),
    [
        ("after_child_run_insert", "step:sub:child"),  # the child row exists, the resolve step is not recorded
        ("after_child_workflow_start", "step:sub:child"),  # the child workflow started, the parent not yet waiting
        ("workflow_mid_step", "step:t:started"),  # inside the child, the parent waiting on it
        ("after_event_write", "step:sub:completed"),  # the child is done, the parent's step event just written
    ],
    ids=["child-row", "child-started", "inside-child", "parent-completing"],
)
def test_a_crash_never_starts_a_second_child(
    wf: Harness, report: Callable[[str], None], crash_at: str, event_key: str  # noqa: F811
) -> None:
    h = wf
    child_workflow = h.create_published_workflow(child_spec())
    parent_workflow = h.create_published_workflow(parent_spec(child_workflow))
    run_id, _before = crash_run(h, parent_workflow, crash_at=crash_at, event_key=event_key)

    recover(h)
    run = h.wait_terminal(run_id)
    assert run["status"] == "completed", (run, h.worker_logs())
    events = h.events(run_id)
    assert [e.event_key for e in events] == PARENT_KEYS and [e.seq for e in events] == list(range(len(events)))

    child_id = next(e for e in events if e.event_key == "step:sub:started").data["child_run_id"]
    assert [(c[0], c[1], c[2]) for c in h.child_runs(run_id)] == [(child_id, "sub", "completed")]
    child_events = h.events(child_id)
    assert [e.event_key for e in child_events] == CHILD_KEYS
    assert [e.seq for e in child_events] == list(range(len(child_events)))
    # One DBOS workflow each, both successful, and nothing else under either id.
    for workflow_id in (run_id, child_id):
        # The run row is terminal a moment before its DBOS workflow records SUCCESS (spans are written after).
        wait_for(lambda: [w[0] for w in h.workflows(workflow_id)] == ["SUCCESS"], timeout=60,
                 what=f"workflow {workflow_id} to succeed")
        assert [w[0] for w in h.workflows(workflow_id)] == ["SUCCESS"], h.workflows(workflow_id)
        assert [w[0] for w in h.workflows_with_prefix(workflow_id)] == [workflow_id]
    # The child's side effect happened exactly once, and its output is the parent step's.
    (ticket,) = h.tickets(child_id)
    assert h.ticket_calls(child_id) == 1
    assert json.loads(run["output"]) == {"result": ticket.ticket_id}
    report(f"sub-workflow {crash_at}[{event_key}]: completed once, one child run, one ticket")
