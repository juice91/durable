"""LLM-judge reusable scorers over the API: the allowed models, the daily budget and on-demand scoring."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from sqlalchemy import text

from eap_run_store import EventLog, RunStore
from eap_run_store.score_budget import JudgeBudgetStore
from eap_schemas.scorers import JudgeBudget, judge_usage_key, score_event_key, score_skip_key

from .mcp_control_helpers import world  # noqa: F401 - fixture
from .test_conversations import finish
from .test_evals_api import API, _agent, api, fake, pg  # noqa: F401
from .test_mcp_control_evals import evals_world, keys  # noqa: F401 - fixture and helper

JUDGE = {"kind": "llm_judge", "rubric": "Polite.", "model": {"provider": "test", "name": "judge"}}


def _drop(app, tenant):
    with app.state.database_engine.begin() as conn:
        conn.execute(text("DELETE FROM scorers WHERE tenant_id = :t"), {"t": tenant})


@pg
def test_an_llm_judge_scorer_needs_an_allowed_model(api, monkeypatch):
    client, app, tenant_of = api
    tenant, h = tenant_of()
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*")
    try:
        r = client.post(f"{API}/scorers", json={"name": "j", "evaluator": JUDGE}, headers=h)
        assert r.status_code == 201, r.text
        scorer = r.json()
        assert scorer["evaluator"]["max_tokens"] == 512
        outside = {**JUDGE, "model": {"provider": "openai", "name": "gpt-x"}}
        r = client.post(f"{API}/scorers", json={"name": "k", "evaluator": outside}, headers=h)
        assert r.status_code == 422 and "not allowed" in r.json()["detail"]
        r = client.patch(f"{API}/scorers/{scorer['id']}", json={"evaluator": outside}, headers=h)
        assert r.status_code == 422 and "not allowed" in r.json()["detail"]
        r = client.post(
            f"{API}/scorers", json={"name": "k", "evaluator": {**JUDGE, "include_expected": True}}, headers=h
        )
        assert r.status_code == 422

        agent = _agent(client, h)
        r = client.put(f"{API}/agents/{agent}/scorers/{scorer['id']}", json={"sampling_rate": "0.25"}, headers=h)
        assert r.status_code == 200, r.text
        [item] = r.json()["items"]
        assert item["sampling_rate"] == 0.25 and item["evaluator"]["model"]["name"] == "judge"
    finally:
        _drop(app, tenant)


@pg
def test_the_judge_budget_shows_the_limits_and_todays_use(api, monkeypatch):
    client, app, tenant_of = api
    tenant, h = tenant_of()
    other, other_h = tenant_of()
    monkeypatch.setenv("EAP_SCORING_JUDGE_DAILY_CALLS", "7")
    monkeypatch.setenv("EAP_SCORING_JUDGE_DAILY_COST_USD", "2.50")
    r = client.get(f"{API}/scorers/judge-budget", headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "daily_call_limit": 7, "daily_cost_limit_usd": "2.50", "calls_today": 0, "cost_today_usd": "0",
        "resets_at": r.json()["resets_at"],
    }
    assert r.json()["resets_at"].endswith("T00:00:00+00:00")

    run_id = uuid.uuid4()
    engine = app.state.database_engine
    RunStore(engine).create_run(tenant, uuid.uuid4(), 1, "q", run_id)
    JudgeBudgetStore(engine).reserve(tenant, run_id, "s1", "test:judge", "wf", JudgeBudget())
    EventLog(engine).append(
        tenant, run_id, score_event_key("s1"), "score", {},
        usage={
            "request_key": judge_usage_key("s1"), "model_id": "test:judge", "provider_model_name": None,
            "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0,
            "usage_measured": True, "cost_usd": "0.0125", "price_source": "override",
        },
    )
    body = client.get(f"{API}/scorers/judge-budget", headers=h).json()
    assert body["calls_today"] == 1 and body["cost_today_usd"] == "0.0125"
    assert client.get(f"{API}/scorers/judge-budget", headers=other_h).json()["calls_today"] == 0

    metrics = client.get(f"{API}/metrics/summary?operation=scoring", headers=h)
    assert metrics.status_code == 200, metrics.text
    assert metrics.json()["current"]["requests"] == 1
    # The run's AG-UI usage and its own totals leave the judge out.
    from eap_api.services.ag_ui import AgUiService

    usage = AgUiService.model_requests(SimpleNamespace(engine=engine), tenant, str(run_id))
    assert usage == {"model_requests": []}


@pg
def test_a_skipped_judge_score_can_be_requested_again(api, fake):
    client, app, tenant_of = api
    tenant, h = tenant_of()
    try:
        scorer = client.post(f"{API}/scorers", json={"name": "j", "evaluator": JUDGE}, headers=h).json()["id"]
        run_id = uuid.uuid4()
        engine = app.state.database_engine
        RunStore(engine).create_run(tenant, uuid.uuid4(), 1, "q", run_id)
        finish(app, str(run_id), "completed", output="done")
        log = EventLog(engine)
        log.append(tenant, run_id, score_skip_key(scorer), "score", {"scorer_id": scorer, "skipped": True})
        r = client.post(f"{API}/runs/{run_id}/score", json={"scorer_ids": [scorer]}, headers=h)
        assert r.status_code == 202, r.text
        assert r.json()["scorer_ids"] == [scorer]
    finally:
        _drop(app, tenant)


def test_the_mcp_tools_create_and_attach_an_llm_judge(evals_world):
    world = evals_world
    _, h, read_key, manage_key = keys(world)
    agent_id = world.publish_agent(h)
    created = world.call(manage_key, "scorer.create", {"name": "Tone", "evaluator": JUDGE})
    assert not created.is_error, created.data
    assert created.data["evaluator"]["kind"] == "llm_judge" and created.data["evaluator"]["max_tokens"] == 512
    attached = world.call(
        manage_key, "scorer.attach", {"agent_id": agent_id, "scorer_id": created.data["id"], "sampling_rate": 0.1}
    )
    assert not attached.is_error, attached.data
    assert attached.data["items"][0]["evaluator"]["kind"] == "llm_judge"
