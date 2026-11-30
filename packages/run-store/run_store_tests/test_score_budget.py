"""Live LLM-judge scorers: the daily judge budget and the scoring usage kept apart from the run's."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from eap_run_store import EventLog, RunStore
from eap_run_store.metrics import OPERATIONS, MetricsQuery, MetricsStore
from eap_run_store.score_budget import JudgeBudgetStore
from eap_run_store.trace import TraceReader, build_trace
from eap_schemas.scorers import JudgeBudget, judge_usage_key, score_event_key

NOW = datetime.now(timezone.utc)


@pytest.fixture
def tenant(engine):
    name = f"test_tenant_{uuid.uuid4().hex[:8]}"
    yield name
    with engine.begin() as conn:
        for table in ("run_model_requests", "execution_events", "runs"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": name})


def _run(engine, tenant) -> uuid.UUID:
    run_id = uuid.uuid4()
    RunStore(engine).create_run(tenant, uuid.uuid4(), 1, "q", run_id)
    return run_id


def _usage(key: str, cost: str | None, tokens: tuple[int, int] = (200, 50)) -> dict:
    return {
        "request_key": key, "model_id": "test:judge", "provider_model_name": None, "input_tokens": tokens[0],
        "output_tokens": tokens[1], "cache_read_tokens": 0, "cache_write_tokens": 0, "usage_measured": True,
        "cost_usd": None if cost is None else Decimal(cost), "price_source": None if cost is None else "override",
    }


def _reserve(budgets, tenant, run_id, scorer="s1", owner="wf", budget=JudgeBudget(daily_calls=10), now=None):
    return budgets.reserve(tenant, run_id, scorer, "test:judge", owner, budget, now=now)


def test_a_reservation_is_one_event_and_belongs_to_its_owner(engine, tenant):
    budgets, run_id = JudgeBudgetStore(engine), _run(engine, tenant)
    assert _reserve(budgets, tenant, run_id, owner="wf-a") == "reserved"
    assert _reserve(budgets, tenant, run_id, owner="wf-a") == "reserved"  # a re-executed step
    assert _reserve(budgets, tenant, run_id, owner="wf-b") == "taken"  # another workflow is judging
    event = EventLog(engine).get_event(tenant, run_id, "score:call:s1")
    assert event.type == "score_judge_requested"
    assert event.data == {"scorer_id": "s1", "model_id": "test:judge", "owner": "wf-a"}
    assert budgets.today(tenant).calls == 1


def test_the_daily_call_cap_is_per_tenant_and_resets_at_midnight_utc(engine, tenant):
    budgets = JudgeBudgetStore(engine)
    budget = JudgeBudget(daily_calls=2)
    first, second, third = (_run(engine, tenant) for _ in range(3))
    assert _reserve(budgets, tenant, first, budget=budget) == "reserved"
    assert _reserve(budgets, tenant, second, budget=budget) == "reserved"
    assert _reserve(budgets, tenant, third, budget=budget) == "calls_exhausted"
    assert EventLog(engine).get_event(tenant, third, "score:call:s1") is None
    assert _reserve(budgets, tenant, first, budget=budget) == "reserved"  # already counted
    other = f"{tenant}-other"
    other_run = _run(engine, other)
    try:
        assert _reserve(budgets, other, other_run, budget=budget) == "reserved"
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM execution_events WHERE tenant_id = :t"), {"t": other})
            conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": other})
    tomorrow = NOW + timedelta(days=1)
    assert _reserve(budgets, tenant, third, budget=budget, now=tomorrow) == "reserved"
    assert _reserve(budgets, tenant, _run(engine, tenant), budget=JudgeBudget(daily_calls=0)) == "calls_exhausted"


def test_the_daily_cost_cap_counts_recorded_judge_cost_only(engine, tenant):
    budgets, log = JudgeBudgetStore(engine), EventLog(engine)
    run_id = _run(engine, tenant)
    budget = JudgeBudget(daily_calls=10, daily_cost_usd=Decimal("0.01"))
    log.append(tenant, run_id, "end", "run_completed", {}, usage=_usage("model:0", "5"))  # the agent's cost
    assert _reserve(budgets, tenant, run_id, "s1", budget=budget) == "reserved"
    log.append(tenant, run_id, score_event_key("s1"), "score", {}, usage=_usage(judge_usage_key("s1"), "0.01"))
    assert _reserve(budgets, tenant, run_id, "s2", budget=budget) == "cost_exhausted"
    today = budgets.today(tenant)
    assert today.calls == 1 and today.cost_usd == Decimal("0.01")


def test_concurrent_reservations_never_pass_the_cap(engine, tenant):
    budgets, runs = JudgeBudgetStore(engine), [_run(engine, tenant) for _ in range(12)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        got = list(pool.map(lambda r: _reserve(budgets, tenant, r, budget=JudgeBudget(daily_calls=4)), runs))
    assert got.count("reserved") == 4 and got.count("calls_exhausted") == 8


def test_judge_usage_is_not_the_runs_own_cost(engine, tenant):
    store, log = RunStore(engine), EventLog(engine)
    run_id = _run(engine, tenant)
    log.append(tenant, run_id, "model:0:final", "model_message", {}, usage=_usage("model:0", "0.002", (10, 5)))
    log.append(tenant, run_id, "end", "run_completed", {"output": "x"})
    store.set_status(tenant, run_id, "completed", "x")
    log.append(
        tenant, run_id, score_event_key("s1"), "score", {"scorer_id": "s1"},
        usage=_usage(judge_usage_key("s1"), "0.5"),
    )
    run = store.get_run(tenant, run_id)
    assert Decimal(str(run["cost_usd"])) == Decimal("0.002")
    assert run["input_tokens"] == 10 and run["output_tokens"] == 5
    assert store.recorded_cost_usd(tenant, run_id) == Decimal("0.002")
    assert store.run_tree_cost(tenant, run_id) == Decimal("0.002")
    chat = store.chat_usage(tenant, [run_id])[str(run_id)]
    assert chat["chat_input_tokens"] == 10 and Decimal(chat["chat_cost_usd"]) == Decimal("0.002")
    trace = build_trace(TraceReader(engine).load(tenant, run_id))
    assert Decimal(trace["totals"]["cost_usd"]) == Decimal("0.002")
    assert trace["totals"]["input_tokens"] == 10 and trace["totals"]["judge_requests"] == 0


def test_metrics_report_scoring_as_its_own_operation(engine, tenant):
    log = EventLog(engine)
    run_id = _run(engine, tenant)
    chat = {**_usage("model:0", "0.002", (10, 5)), "model_id": "test:agent"}
    log.append(tenant, run_id, "model:0:final", "model_message", {}, usage=chat)
    log.append(tenant, run_id, score_event_key("s1"), "score", {}, usage=_usage(judge_usage_key("s1"), "0.5"))
    assert "scoring" in OPERATIONS
    query = MetricsQuery(tenant_id=tenant, start=NOW - timedelta(hours=1), end=NOW + timedelta(hours=1))
    operations = MetricsStore(engine).summary(query)["current"]["operations"]
    assert operations["scoring"]["requests"] == 1 and Decimal(str(operations["scoring"]["cost_usd"])) == Decimal("0.5")
    assert operations["chat"]["requests"] == 1 and operations["judge"]["requests"] == 0
    scoring = MetricsQuery(
        tenant_id=tenant, start=query.start, end=query.end, operation="scoring"
    )
    assert MetricsStore(engine).summary(scoring)["current"]["requests"] == 1
    # The judge's model is not a model the run used.
    store = RunStore(engine)
    assert store.list_runs(tenant, model="test:judge") == []
    assert [str(r["id"]) for r in store.list_runs(tenant, model="test:agent")] == [str(run_id)]
