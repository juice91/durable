"""Eval trials (0071_eval_trials): a case runs several times in one eval run. Results are keyed by
(run, case, trial); judge usage and the cost of a trial are its own; aggregates average per case; compare
groups by case; reads and the cursor include the trial; the trace has a child run per trial."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from eap_run_store import (
    CaseResultWrite,
    EvalStore,
    EventLog,
    RunStore,
    aggregate_results,
    case_event_key,
    judge_request_key,
)
from eap_run_store.evals import EvalCaseResultModel
from eap_run_store.trace import RunData, TraceInput, build_trace
from eap_schemas.evals import MAX_EVAL_RESULTS, EvalSuiteInvalid, EvalSuiteSnapshot

T0 = datetime(2026, 12, 15, 9, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        for sql in (
            "DELETE FROM eval_case_results WHERE tenant_id = :t",
            "DELETE FROM run_model_requests WHERE tenant_id = :t",
            "DELETE FROM execution_events WHERE tenant_id = :t",
            "DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL",
            "DELETE FROM runs WHERE tenant_id = :t",
            "DELETE FROM eval_suites WHERE tenant_id = :t",
        ):
            conn.execute(text(sql), {"t": tenant_id})


@pytest.fixture
def store(engine):
    return EvalStore(engine)


def _usage(key: str, cost: str | None) -> dict:
    return {
        "request_key": key, "model_id": "test:echo", "provider_model_name": None, "input_tokens": 10,
        "output_tokens": 5, "cache_read_tokens": 0, "cache_write_tokens": 0, "usage_measured": True,
        "cost_usd": None if cost is None else Decimal(cost), "price_source": None if cost is None else "test",
    }


def _run(engine, store, tenant, n=2, trials=3):
    suite = store.create_suite(tenant, "ag", f"s-{uuid4().hex[:6]}", evaluators=[{"kind": "equals_expected"}])
    for i in range(n):
        store.add_case(tenant, suite.id, {"name": f"c{i}", "input": f"in {i}", "expected_output": i})
    snap = store.snapshot(tenant, suite.id, trials=trials)
    run_id = uuid4()
    RunStore(engine).create_eval_run(tenant, "ag", 1, suite.id, snap.canonical_json(), run_id)
    return str(run_id), snap


def _child(engine, tenant, parent, case, trial, cost):
    child = uuid4()
    RunStore(engine).create_eval_child_run(tenant, parent, case.id, "ag", 1, "in", child, trial=trial)
    EventLog(engine).append(tenant, child, "model:0:final", "model_message", {}, usage=_usage("model:0", cost))
    return str(child)


def _record(engine, store, tenant, run_id, case, trial, status, *, score=None, cost="0.25", judge=(), duration=None):
    child = _child(engine, tenant, run_id, case, trial, cost) if cost is not None else None
    return store.record_case_result(
        tenant, run_id,
        CaseResultWrite(
            case_id=case.id, trial=trial, case_name=case.name, position=case.position, status=status,
            child_run_id=child, error_code="agent_error" if status == "error" else None,
            scores={} if score is None else {"judge": {"value": score}}, duration_ms=duration,
        ),
        judge_usage=[_usage(judge_request_key(case.id, i, trial), c) for i, c in enumerate(judge)],
    )


# ---------------------------------------------------------------------------- the snapshot


def test_snapshot_trials_are_left_out_of_the_hash_and_of_the_text_when_one():
    case = {"id": str(uuid4()), "position": 0, "name": "a", "input": "x"}
    base = {"suite_id": str(uuid4()), "name": "s", "cases": [case]}
    one, three = EvalSuiteSnapshot(**base), EvalSuiteSnapshot(**base, trials=3)
    assert one.suite_hash() == three.suite_hash()
    assert '"trials"' not in one.canonical_json() and '"trials":3' in three.canonical_json()
    assert EvalSuiteSnapshot.model_validate_json(three.canonical_json()).trials == 3
    assert EvalSuiteSnapshot.model_validate_json(one.canonical_json()).trials == 1


def test_a_one_trial_snapshot_parses_under_the_model_of_the_previous_release():
    """The previous release's model (extra="forbid", no `trials`) takes the new canonical text of trials = 1."""
    from pydantic import BaseModel, ConfigDict

    from eap_schemas.evals import EvalCaseSnapshot, EvaluatorSpec

    class Previous(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        suite_id: str
        name: str
        evaluators: tuple[EvaluatorSpec, ...] = ()
        cases: tuple[EvalCaseSnapshot, ...]
        max_concurrency: int = 4

    case = {"id": str(uuid4()), "position": 0, "name": "a", "input": "x"}
    snap = EvalSuiteSnapshot(suite_id=str(uuid4()), name="s", cases=[case])
    assert Previous.model_validate_json(snap.canonical_json()).max_concurrency == 4


def test_cases_times_trials_over_the_limit_is_refused(store, tenant):
    suite = store.create_suite(tenant, "ag", "big")
    store.add_case(tenant, suite.id, {"name": "a", "input": "x"})
    case = {"id": str(uuid4()), "position": 0, "name": "a", "input": "x"}
    cases = [{**case, "id": str(uuid4()), "name": f"c{i}", "position": i} for i in range(101)]
    EvalSuiteSnapshot(suite_id=str(uuid4()), name="s", cases=cases[:100], trials=10)  # 1,000 is allowed
    with pytest.raises(ValueError, match="over the limit"):
        EvalSuiteSnapshot(suite_id=str(uuid4()), name="s", cases=cases, trials=10)  # 1,010
    assert MAX_EVAL_RESULTS == 1000
    with pytest.raises(EvalSuiteInvalid):
        store.snapshot(tenant, suite.id, trials=11)


# ---------------------------------------------------------------------------- results


def test_trials_are_separate_results_with_their_own_event_judge_rows_and_cost(engine, store, tenant):
    run_id, snap = _run(engine, store, tenant, n=1, trials=3)
    [case] = snap.ordered_cases()
    costs = []
    for trial in range(3):
        result, created = _record(
            engine, store, tenant, run_id, case, trial, "passed", score=1.0, cost="0.25", judge=("0.01", "0.02")
        )
        assert created and result.trial == trial
        costs.append(result.cost_usd)
    # A trial's cost is its child run plus its own two judge rows: 0.25 + 0.01 + 0.02 (trial 0 does not take the others' rows).
    assert costs == [Decimal("0.28")] * 3
    again, created = _record(engine, store, tenant, run_id, case, 1, "failed", cost=None)
    assert not created and again.status == "passed"  # a repeat of a trial returns the first result
    results = store.list_case_results(tenant, run_id)
    assert [(r.case_id, r.trial) for r in results] == [(case.id.__str__(), t) for t in range(3)]
    with engine.connect() as conn:
        keys = sorted(conn.execute(
            text("SELECT request_key FROM run_model_requests WHERE run_id = :r"), {"r": run_id}
        ).scalars())
        events = sorted(conn.execute(
            text("SELECT event_key FROM execution_events WHERE run_id = :r AND type = 'eval_case_result'"), {"r": run_id}
        ).scalars())
        total = conn.execute(
            text("SELECT sum(cost_usd) FROM run_model_requests WHERE run_id = :r"), {"r": run_id}
        ).scalar_one()
    cid = str(case.id)
    assert keys == sorted([
        f"judge:{cid}:0", f"judge:{cid}:1", f"judge:{cid}:1:0", f"judge:{cid}:1:1", f"judge:{cid}:2:0", f"judge:{cid}:2:1",
    ])
    assert events == sorted([case_event_key(cid), f"case:{cid}:1", f"case:{cid}:2"])
    assert total == Decimal("0.09")  # judge rows only: 3 trials x (0.01 + 0.02)
    assert sum(r.cost_usd for r in results) == Decimal("0.84")


def test_a_judge_key_of_another_trial_is_refused(engine, store, tenant):
    run_id, snap = _run(engine, store, tenant, n=1, trials=3)
    [case] = snap.ordered_cases()
    with pytest.raises(ValueError, match="judge usage request_key"):
        store.record_case_result(
            tenant, run_id,
            CaseResultWrite(case_id=case.id, trial=1, case_name="c0", position=0, status="passed"),
            judge_usage=[_usage(judge_request_key(case.id, 0, 0), "0.01")],
        )
    with pytest.raises(ValueError, match="trial"):
        store.record_case_result(
            tenant, run_id, CaseResultWrite(case_id=case.id, trial=10, case_name="c0", position=0, status="passed")
        )


def test_the_previous_releases_insert_without_a_trial_still_works_and_is_idempotent(engine, store, tenant):
    run_id, snap = _run(engine, store, tenant, n=1, trials=1)
    [case] = snap.ordered_cases()
    table = EvalCaseResultModel.__table__

    def old_insert():  # no `trial` column named, conflict on the constraint name, as the previous release does
        with engine.begin() as conn:
            conn.execute(
                pg_insert(table)
                .values(tenant_id=tenant, run_id=run_id, case_id=str(case.id), case_name="c0", position=0, status="passed")
                .on_conflict_do_nothing(constraint="eval_case_results_pkey")
            )

    old_insert()
    old_insert()
    assert [(r.trial, r.status) for r in store.list_case_results(tenant, run_id)] == [(0, "passed")]


def test_results_page_by_position_case_and_trial_without_skips_or_repeats(engine, store, tenant):
    run_id, snap = _run(engine, store, tenant, n=3, trials=3)
    for case in snap.ordered_cases():
        for trial in (2, 0, 1):  # written out of order
            _record(engine, store, tenant, run_id, case, trial, "passed", cost=None)
    everything = [(r.position, r.case_id, r.trial) for r in store.list_case_results(tenant, run_id)]
    assert len(everything) == 9 and everything == sorted(everything)
    seen: list[tuple[int, str, int]] = []
    after = None
    while True:
        page = store.list_case_results(tenant, run_id, after=after, limit=2)
        seen += [(r.position, r.case_id, r.trial) for r in page]
        if len(page) < 2:
            break
        after = (page[-1].position, page[-1].case_id, page[-1].trial)
    assert seen == everything
    # A cursor of a one-trial run (position, case id) means trial 0.
    first = everything[0]
    assert [(r.position, r.case_id, r.trial) for r in store.list_case_results(tenant, run_id, after=first[:2])] == everything[1:]


# ---------------------------------------------------------------------------- aggregates


def test_aggregates_average_per_case_with_an_errored_trial(engine, store, tenant):
    run_id, snap = _run(engine, store, tenant, n=2, trials=3)
    a, b = snap.ordered_cases()
    for trial, (status, score) in enumerate([("passed", 1.0), ("failed", 0.5), ("error", None)]):
        _record(engine, store, tenant, run_id, a, trial, status, score=score, cost="0.1", duration=100 + trial)
    for trial in range(3):
        _record(engine, store, tenant, run_id, b, trial, "passed", score=0.25, cost="0.1", duration=300)
    agg = store.aggregates(tenant, run_id)
    assert (agg["cases"], agg["trials"], agg["passed"], agg["failed"], agg["errors"]) == (2, 3, 4, 1, 1)
    # Case a passed 1 of 3, case b 3 of 3: the mean of the fractions, not 4 of 6 results.
    assert agg["pass_rate"] == pytest.approx((1 / 3 + 1) / 2, abs=1e-6)
    assert agg["flaky_cases"] == 1
    # The errored trial has no score: case a averages 0.75, case b 0.25, the run 0.5 (not (1 + .5 + .75) / 5).
    assert agg["scores_avg"] == {"judge": 0.5}
    assert agg["cost_usd"] == "0.6000000000"
    low, high = agg["pass_rate_interval"]
    assert 0 < low < agg["pass_rate"] < high < 1


# ---------------------------------------------------------------------------- compare


def _two_runs(engine, store, tenant, base_trials, target_trials, n=2):
    suite = store.create_suite(tenant, "ag", f"s-{uuid4().hex[:6]}", evaluators=[{"kind": "equals_expected"}])
    for i in range(n):
        store.add_case(tenant, suite.id, {"name": f"c{i}", "input": f"in {i}", "expected_output": i})
    runs = []
    for trials in (base_trials, target_trials):
        snap = store.snapshot(tenant, suite.id, trials=trials)
        run_id = uuid4()
        RunStore(engine).create_eval_run(tenant, "ag", 1, suite.id, snap.canonical_json(), run_id)
        runs.append((str(run_id), snap))
    return runs


def _fill(engine, store, tenant, run, passes):
    run_id, snap = run
    for case, count in zip(snap.ordered_cases(), passes):
        for trial in range(snap.trials):
            _record(engine, store, tenant, run_id, case, trial, "passed" if trial < count else "failed", cost=None)


def test_compare_3_against_3_trials_groups_by_case_with_fractions(engine, store, tenant):
    base, target = _two_runs(engine, store, tenant, 3, 3)
    _fill(engine, store, tenant, base, [3, 1])
    _fill(engine, store, tenant, target, [1, 1])
    out = store.compare(tenant, base[0], target[0])
    assert len(out["cases"]) == 2  # one row per case, not per trial
    first, second = out["cases"]
    assert (first["base_trials"], first["target_trials"]) == (3, 3)
    assert (first["base_pass_fraction"], first["target_pass_fraction"]) == (1.0, pytest.approx(1 / 3, abs=1e-6))
    assert first["change"] == "changed" and second["change"] == "unchanged"  # no fixed or regressed with trials
    assert first["base_status"] == "passed" and first["target_status"] == "mixed"
    assert out["summary"]["changed"] == 1 and out["summary"]["fixed"] == out["summary"]["regressed"] == 0
    assert out["base"]["aggregates"]["trials"] == 3


def test_compare_1_against_5_trials_gives_no_old_labels(engine, store, tenant):
    base, target = _two_runs(engine, store, tenant, 1, 5)
    _fill(engine, store, tenant, base, [0, 1])
    _fill(engine, store, tenant, target, [5, 5])
    out = store.compare(tenant, base[0], target[0])
    assert [c["change"] for c in out["cases"]] == ["changed", "unchanged"]
    assert out["cases"][0]["base_trials"] == 1 and out["cases"][0]["target_trials"] == 5
    assert out["summary"]["fixed"] == out["summary"]["regressed"] == 0
    assert out["summary"]["pass_rate_delta"] == pytest.approx(0.5, abs=1e-6)  # (1 + 1) / 2 against (0 + 1) / 2


def test_compare_of_one_trial_runs_keeps_the_old_labels_once_per_case(engine, store, tenant):
    base, target = _two_runs(engine, store, tenant, 1, 1)
    _fill(engine, store, tenant, base, [0, 1])
    _fill(engine, store, tenant, target, [1, 0])
    out = store.compare(tenant, base[0], target[0])
    assert [c["change"] for c in out["cases"]] == ["fixed", "regressed"]
    assert (out["summary"]["fixed"], out["summary"]["regressed"]) == (1, 1)


# ---------------------------------------------------------------------------- the trace


def _trace_run(**kw):
    base = {
        "id": "r", "kind": "agent", "status": "completed", "display_status": "completed", "agent_id": "a1",
        "agent_version": 1, "created_at": T0, "started_at": T0, "finished_at": T0 + timedelta(seconds=60),
        "updated_at": T0 + timedelta(seconds=60), "input": "hi", "output": "done",
    }
    base.update(kw)
    return base


def _row(key, run_id):
    return {
        "run_id": run_id, "request_key": key, "model_id": "test:judge", "provider_model_name": None,
        "input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 0, "cache_write_tokens": 0,
        "usage_measured": True, "cost_usd": Decimal("0.001"), "price_source": "override", "operation": "chat",
    }


def test_the_trace_has_a_child_and_judge_rows_per_trial():
    cid = "k1"
    children = [
        RunData(
            run=_trace_run(id=f"c{t}", parent_run_id="e1", parent_step_id=f"case:{cid}" if t == 0 else f"case:{cid}:{t}",
                           created_at=T0 + timedelta(seconds=t), started_at=T0 + timedelta(seconds=t)),
            events=[], requests={},
        )
        for t in range(3)
    ]
    rows = [
        (case_event_key(cid, t), "eval_case_result", {"case_id": cid, "position": 0, "status": "passed", "trial": t} if t else
         {"case_id": cid, "position": 0, "status": "passed"})
        for t in range(3)
    ]
    events = [
        {"seq": i + 1, "event_key": k, "type": ty, "data": d, "ts": T0 + timedelta(seconds=10 * (i + 1))}
        for i, (k, ty, d) in enumerate(rows)
    ]
    requests = {
        judge_request_key(cid, i, t): _row(judge_request_key(cid, i, t), "e1") for t in range(3) for i in range(2)
    }
    root = RunData(run=_trace_run(id="e1", kind="eval"), events=events, requests=requests)
    trace = build_trace(TraceInput(root=root, children=children))
    cases = [s for s in trace["spans"] if s["kind"] == "eval_case"]
    assert [(s["id"], s["attributes"]["trial"]) for s in cases] == [("e1:case:k1", 0), ("e1:case:k1:1", 1), ("e1:case:k1:2", 2)]
    for span, trial in zip(cases, range(3)):
        judges = [s for s in trace["spans"] if s["kind"] == "judge" and s["parent_id"] == span["id"]]
        assert [j["attributes"]["request_key"] for j in judges] == [judge_request_key(cid, i, trial) for i in range(2)]
        kids = [s for s in trace["spans"] if s["kind"] == "child_run" and s["parent_id"] == span["id"]]
        assert len(kids) == 1 and kids[0]["id"].endswith(f"c{trial}")
    assert trace["totals"]["judge_requests"] == 6
