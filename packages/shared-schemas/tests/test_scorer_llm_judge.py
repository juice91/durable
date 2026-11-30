"""LLM-judge reusable scorers: the evaluator's rules and the daily judge budget settings."""

from decimal import Decimal

import pytest

from eap_schemas.scorers import ScorerInvalid, judge_budget_from_env, validate_scorer_evaluator

JUDGE = {"kind": "llm_judge", "rubric": "Polite.", "model": {"provider": "test", "name": "judge"}}


def test_an_llm_judge_scorer_gets_a_token_limit_and_keeps_its_fields():
    out = validate_scorer_evaluator(JUDGE)
    assert out["kind"] == "llm_judge" and out["max_tokens"] == 512 and out["include_input"] is False
    assert validate_scorer_evaluator({**JUDGE, "max_tokens": 200, "include_input": True})["max_tokens"] == 200
    assert validate_scorer_evaluator(out) == out  # stored form validates again


@pytest.mark.parametrize(
    ("data", "path"),
    [
        ({"kind": "llm_judge", "rubric": "x"}, "evaluator.model"),
        ({**JUDGE, "max_tokens": 10}, "evaluator.max_tokens"),
        ({**JUDGE, "max_tokens": 100_000}, "evaluator.max_tokens"),
        ({**JUDGE, "include_expected": True}, "evaluator.include_expected"),  # a live run has no expected output
        ({**JUDGE, "surprise": 1}, "evaluator.surprise"),
    ],
)
def test_bad_llm_judge_scorers_are_refused(data, path):
    with pytest.raises(ScorerInvalid) as caught:
        validate_scorer_evaluator(data)
    assert caught.value.path == path


def test_the_judge_budget_comes_from_the_environment():
    assert judge_budget_from_env({}).daily_calls == 500
    assert judge_budget_from_env({}).daily_cost_usd is None
    budget = judge_budget_from_env(
        {"EAP_SCORING_JUDGE_DAILY_CALLS": "20", "EAP_SCORING_JUDGE_DAILY_COST_USD": "1.50"}
    )
    assert budget.daily_calls == 20 and budget.daily_cost_usd == Decimal("1.50")
    assert judge_budget_from_env({"EAP_SCORING_JUDGE_DAILY_CALLS": "0"}).daily_calls == 0  # judging off
    for bad in ({"EAP_SCORING_JUDGE_DAILY_CALLS": "-1"}, {"EAP_SCORING_JUDGE_DAILY_CALLS": "many"},
                {"EAP_SCORING_JUDGE_DAILY_COST_USD": "free"}, {"EAP_SCORING_JUDGE_DAILY_COST_USD": "-2"},
                {"EAP_SCORING_JUDGE_DAILY_COST_USD": "NaN"}):
        with pytest.raises(ValueError):
            judge_budget_from_env(bad)
