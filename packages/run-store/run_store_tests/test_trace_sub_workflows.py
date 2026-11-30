"""Sub-workflows in the trace: a `workflow` step's child run nests under the step's span, with its own steps and,
below them, its own children; the totals sum the whole tree."""

from __future__ import annotations

from uuid import uuid4

from eap_run_store.trace import TraceReader

from .test_trace import AGENT_EVENTS, _by_id, _finish, _seed, _usage, tenant  # noqa: F401 - fixture


def _workflow_events(step: str, child: str, kind: str = "workflow") -> list:
    return [
        ("start", "run_started", {"kind": "workflow", "input": {}}),
        (f"step:{step}:started", "step_started", {"step_id": step, "step_type": kind, "child_run_id": child}),
        (f"step:{step}:completed", "step_completed", {"step_id": step, "output": "ok"}),
        ("end", "run_completed", {"output": '"ok"', "result": "ok"}),
    ]


def test_a_sub_workflow_nests_under_its_step_with_its_own_children(engine, run_store, event_log, tenant):  # noqa: F811
    top, middle, agent = uuid4(), uuid4(), uuid4()
    run_store.create_workflow_run(tenant, uuid4(), 1, "{}", top)
    run_store.create_child_workflow_run(tenant, uuid4(), 1, "{}", middle, top, "sub")
    run_store.create_child_agent_run(tenant, uuid4(), 1, "x", agent, middle, "ask")
    _seed(engine, event_log, tenant, top, _workflow_events("sub", str(middle)))
    _seed(engine, event_log, tenant, middle, _workflow_events("ask", str(agent), "agent"))
    _seed(engine, event_log, tenant, agent, AGENT_EVENTS, {"model:0:final": _usage("model:0", 7, 3, "0.001")})
    for run_id in (top, middle, agent):
        _finish(engine, run_store, tenant, run_id)

    trace = TraceReader(engine).read(tenant, top)
    spans = _by_id(trace)
    assert spans[f"run:{middle}"]["parent_id"] == f"{top}:step:sub" and spans[f"run:{middle}"]["kind"] == "child_run"
    assert spans[f"{middle}:step:ask"]["parent_id"] == f"run:{middle}"
    assert spans[f"run:{agent}"]["parent_id"] == f"{middle}:step:ask"
    assert trace["totals"]["runs"] == 3 and trace["totals"]["input_tokens"] == 7
    assert run_store.run_tree_cost(tenant, top) > 0
