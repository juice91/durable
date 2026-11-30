"""Reusable scorers (W2.3): contracts shared by the API and the worker.

A scorer is one named `eap_schemas.evals` evaluator the worker applies to the output of a finished
agent run. The kinds that make sense on a live run (no expected output, no case):

- `contains {value, case_sensitive}`: `value` is required (there is no case to default from);
- `regex {pattern}`, `schema_valid {json_schema?}` (default: the agent's output schema),
  `field_equals {path, value}`, `max_cost {usd}`;
- `llm_judge {rubric, model, include_input, pass_threshold?, max_tokens}` (`LlmJudgeScorer`): a model
  grades the output after the run. `include_expected` is refused. Judge calls count against the
  tenant's daily budget (`judge_budget_from_env`).

`equals_expected` (needs an expected output) and `max_duration` are refused. The result of a scorer
on a run is the `score` run event: `SCORE_EVENT_KEY_PREFIX + scorer_id`, data `{scorer, scorer_id,
score, passed, reason}` (an LLM judge adds `model_id` and `cost_usd`). A judge call that the daily
budget refused is recorded under `score_skip_key` instead, with `skipped: true`, so the run can be
scored again later. `judge_usage_key` is the judge call's usage row on the scored run: it is the
scoring cost, never part of the run's own totals.

No I/O.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import Field, TypeAdapter, ValidationError, field_validator

from eap_schemas.evals import EvaluatorSpec, LlmJudge

SCORE_EVENT_TYPE = "score"
SCORE_EVENT_KEY_PREFIX = "score:"
SCORER_KINDS = ("contains", "regex", "schema_valid", "field_equals", "max_cost", "llm_judge")
JUDGE_KIND = "llm_judge"
DEFAULT_JUDGE_MAX_TOKENS = 512
MIN_JUDGE_MAX_TOKENS = 64
MAX_JUDGE_MAX_TOKENS = 4096

# A judge call's usage row on the scored run (`run_model_requests.request_key`).
SCORING_USAGE_PREFIX = "score:judge:"

JUDGE_DAILY_CALLS_ENV = "EAP_SCORING_JUDGE_DAILY_CALLS"
JUDGE_DAILY_COST_ENV = "EAP_SCORING_JUDGE_DAILY_COST_USD"
DEFAULT_JUDGE_DAILY_CALLS = 500
MAX_SCORERS_PER_AGENT = 10
MAX_SCORER_REASON_CHARS = 2000

_ADAPTER: TypeAdapter[Any] = TypeAdapter(EvaluatorSpec)


class ScorerInvalid(ValueError):
    """A scorer's evaluator breaks the rules (`scorer_invalid`). Carries a fixed reason, no values."""

    code = "scorer_invalid"

    def __init__(self, reason: str, path: str = "evaluator") -> None:
        self.reason = reason
        self.path = path
        super().__init__(reason, path)


def score_event_key(scorer_id: str) -> str:
    return f"{SCORE_EVENT_KEY_PREFIX}{scorer_id}"


def score_skip_key(scorer_id: str) -> str:
    return f"{SCORE_EVENT_KEY_PREFIX}skip:{scorer_id}"


def score_call_key(scorer_id: str) -> str:
    """The event that reserves a run's judge call against the daily budget."""
    return f"{SCORE_EVENT_KEY_PREFIX}call:{scorer_id}"


def judge_usage_key(scorer_id: str) -> str:
    return f"{SCORING_USAGE_PREFIX}{scorer_id}"


class LlmJudgeScorer(LlmJudge):
    """An `llm_judge` that scores live runs: bounded answer length, no expected output."""

    max_tokens: int = Field(default=DEFAULT_JUDGE_MAX_TOKENS, ge=MIN_JUDGE_MAX_TOKENS, le=MAX_JUDGE_MAX_TOKENS)

    @field_validator("include_expected")
    @classmethod
    def _no_expected(cls, v: bool) -> bool:
        if v:
            raise ValueError("a live run has no expected output")
        return v


@dataclass(frozen=True)
class JudgeBudget:
    """The per-tenant limit on live judge calls in one UTC day. `daily_calls` 0 turns live judging
    off; `daily_cost_usd` None sets no cost limit."""

    daily_calls: int = DEFAULT_JUDGE_DAILY_CALLS
    daily_cost_usd: Decimal | None = None


def judge_budget_from_env(env: Mapping[str, str] | None = None) -> JudgeBudget:
    """The budget from the environment (the API and the worker read the same variables); ValueError
    naming the variable on a bad value."""
    env = os.environ if env is None else env
    calls = DEFAULT_JUDGE_DAILY_CALLS
    raw = (env.get(JUDGE_DAILY_CALLS_ENV) or "").strip()
    if raw:
        if not raw.isascii() or not raw.isdigit():
            raise ValueError(f"{JUDGE_DAILY_CALLS_ENV} must be a whole number, 0 or more")
        calls = int(raw)
    cost: Decimal | None = None
    raw = (env.get(JUDGE_DAILY_COST_ENV) or "").strip()
    if raw:
        try:
            cost = Decimal(raw)
        except InvalidOperation:
            cost = None
        if cost is None or not cost.is_finite() or cost < 0:
            raise ValueError(f"{JUDGE_DAILY_COST_ENV} must be an amount in USD, 0 or more")
    return JudgeBudget(calls, cost)


def validate_scorer_evaluator(data: Any) -> dict[str, Any]:
    """The evaluator as canonical JSON, or ScorerInvalid."""
    if not isinstance(data, dict):
        raise ScorerInvalid("the evaluator must be an object")
    kind = data.get("kind")
    if kind not in SCORER_KINDS:
        raise ScorerInvalid(f"kind must be one of: {', '.join(SCORER_KINDS)}", "evaluator.kind")
    judge = kind == JUDGE_KIND
    try:
        parsed = LlmJudgeScorer.model_validate(data) if judge else _ADAPTER.validate_python(data)
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_context=False, include_input=False)[0]
        # The union's errors start with the kind tag; the judge model's do not.
        loc = ".".join(str(p) for p in first["loc"][0 if judge else 1 :]) or "evaluator"
        raise ScorerInvalid(str(first["msg"]), f"evaluator.{loc}" if loc != "evaluator" else loc) from None
    if kind == "contains" and parsed.value is None:
        raise ScorerInvalid("value is required", "evaluator.value")
    return parsed.model_dump(mode="json")
