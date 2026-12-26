"""Eval trials on the in-process worker: `eap.eval_run` with `trials` > 1 makes one child run per
(case, trial) with its own id, event key, trace parent step and judge usage rows; a case's trials may span
batches; cases x trials over 1,000 is refused; a run of one trial keeps the ids of the release before trials."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

import pytest

from eap_run_store.evals import EvalStore
from eap_worker.eval_run import eval_child_run_id
from worker_tests.conftest import APP_VERSION, event_rows, wait_terminal
from worker_tests.eval_run_helpers import (
    JUDGE,
    child_runs,
    cleanup_evals,
    create_suite,
    results,
    start_eval,
    usage_keys,
)
from worker_tests.workflow_run_helpers import agent_spec, cleanup_definitions, publish_agent

JUDGED = [
    {"kind": "contains", "value": "Echo:"},
    {"kind": "llm_judge", "rubric": "MUST_CONTAIN:word", "model": JUDGE, "name": "judge"},
]


@pytest.fixture
def defs(worker, tenant):
    yield
    cleanup_evals(worker.engine, tenant)
    cleanup_definitions(worker.engine, tenant)


def _start(worker, client, tenant, cases, evaluators, **kwargs):
    agent_id = publish_agent(worker.engine, tenant, agent_spec("echo"))
    suite_id = create_suite(worker.engine, tenant, agent_id, cases, evaluators)
    run_id = start_eval(worker.engine, worker.run_store, client, tenant_id=tenant, agent_id=agent_id,
                        suite_id=suite_id, app_version=APP_VERSION, **kwargs)
    return agent_id, suite_id, run_id


def test_three_trials_make_a_child_per_trial_with_trial_scoped_keys_across_batches(worker, client, tenant, defs):
    cases = [{"name": f"case {i}", "input": f"word{i}"} for i in range(2)]
    # Batches of two (case, trial) pairs: c0 t0 + t1 | c0 t2 + c1 t0 | c1 t1 + t2, so c0's and c1's trials span batches.
    _, _, run_id = _start(worker, client, tenant, cases, JUDGED, trials=3, max_concurrency=2)
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=120)
    assert run["status"] == "completed", run

    rows = results(worker.engine, tenant, run_id)
    assert [(r.case_name, r.trial) for r in rows] == [(c["name"], t) for c in cases for t in range(3)]
    assert all(r.status == "passed" for r in rows)
    child_ids = [r.child_run_id for r in rows]
    assert len(set(child_ids)) == 6
    assert child_ids == [eval_child_run_id(str(run_id), r.case_id, r.trial) for r in rows]
    assert rows[0].child_run_id == eval_child_run_id(str(run_id), rows[0].case_id)  # trial 0 keeps today's id

    def step(r) -> str:
        return f"case:{r.case_id}" if r.trial == 0 else f"case:{r.case_id}:{r.trial}"

    assert {c.id: c.parent_step_id for c in child_runs(worker.engine, run_id)} == {r.child_run_id: step(r) for r in rows}

    # One judge usage row per trial: `judge:{case}:{i}` for trial 0, `judge:{case}:{t}:{i}` after it (i = 1).
    def judge_key(r) -> str:
        return f"judge:{r.case_id}:1" if r.trial == 0 else f"judge:{r.case_id}:{r.trial}:1"

    assert usage_keys(worker.engine, run_id) == sorted(judge_key(r) for r in rows)
    for r in rows:  # a trial's cost counts its child and its own judge row only
        assert r.cost_usd == worker.run_store.get_run(tenant, r.child_run_id)["cost_usd"] + Decimal("0.0004")
    assert run["cost_usd"] == sum((r.cost_usd for r in rows), Decimal(0))

    events = event_rows(worker.engine, run_id)
    assert [e[1] for e in events[1:-1]] == [step(r) for r in rows]
    started = events[0][3]
    assert started["trials"] == 3 and started["cases"] == 2
    agg = events[-1][3]["aggregates"]
    assert (agg["cases"], agg["trials"], agg["passed"], agg["pass_rate"], agg["flaky_cases"]) == (2, 3, 6, 1.0, 0)
    assert worker.run_store.get_run(tenant, run_id)["status"] == "completed"


def test_a_one_trial_run_records_what_it_did_before_trials(worker, client, tenant, defs):
    _, _, run_id = _start(worker, client, tenant, [{"name": "one", "input": "word"}], JUDGED)
    assert wait_terminal(worker.run_store, tenant, run_id, timeout=120)["status"] == "completed"
    (row,) = results(worker.engine, tenant, run_id)
    assert row.trial == 0 and row.child_run_id == eval_child_run_id(str(run_id), row.case_id)
    events = event_rows(worker.engine, run_id)
    assert "trials" not in events[0][3]
    assert events[1][1] == f"case:{row.case_id}" and "trial" not in events[1][3]
    assert usage_keys(worker.engine, run_id) == [f"judge:{row.case_id}:1"]


def test_cases_times_trials_over_1000_fails_the_run(worker, client, tenant, defs):
    cases = [{"name": f"c{i}", "input": "x"} for i in range(101)]
    agent_id = publish_agent(worker.engine, tenant, agent_spec("echo"))
    suite_id = create_suite(worker.engine, tenant, agent_id, cases, [{"kind": "contains", "value": "x"}])
    store = EvalStore(worker.engine)
    # The API refuses the snapshot; a hand-made input (trials are not in the hash) must not run either.
    with pytest.raises(Exception, match="over the limit"):
        store.snapshot(tenant, suite_id, agent_id=agent_id, trials=10)
    one = json.loads(store.snapshot(tenant, suite_id, agent_id=agent_id).canonical_json())
    forged = json.dumps({**one, "trials": 10}, sort_keys=True, separators=(",", ":"))
    run_id = start_eval(worker.engine, worker.run_store, client, tenant_id=tenant, agent_id=agent_id,
                        suite_id=suite_id, app_version=APP_VERSION, input_json=forged)
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=120)
    end = event_rows(worker.engine, run_id)[-1]
    assert run["status"] == "failed" and end[2] == "run_failed" and end[3]["error_code"] == "eval_suite_invalid"
    assert results(worker.engine, tenant, run_id) == [] and child_runs(worker.engine, run_id) == []


def test_child_run_ids_per_trial_are_distinct_and_trial_zero_is_unchanged():
    assert eval_child_run_id("r", "c", 0) == eval_child_run_id("r", "c")
    assert len({eval_child_run_id("r", "c", t) for t in range(10)}) == 10
    assert uuid.UUID(eval_child_run_id("r", "c", 3))
