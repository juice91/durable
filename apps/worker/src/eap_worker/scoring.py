"""Reusable scorers on live agent runs (W2.3): the `score` run events.

A scorer (eap_run_store.scorers, 0020_scorers) is one deterministic evaluator attached to an agent.
`eap.start_run` reads the agent's attached scorers into the link (only when there are any, and only
for a top-level run: not an eval case child or a workflow step), so an agent without scorers keeps
its exact step layout. After `eap.finish_run` of a run that COMPLETED with an answer, one step
scores it:

    eap.finish_run
    eap.score_run       reads the run's recorded output and cost, applies each sampled scorer with the
                        eval runner's evaluators (eap_worker.evaluators.score_deterministic) and
                        appends one `score` event per scorer, key `score:{scorer_id}`:
                        {scorer, scorer_id, score, passed, reason}. No output text.

The events are written after `end` (store.POST_END_EVENT_KEY_PREFIXES allows `score:`), idempotent by
key, so a replayed step writes nothing twice. Sampling is a stable function of (run, scorer). A scorer
that raises is `passed: false`, `score: null` with a fixed reason; scoring never changes the run's
status or fails the run. Only the worker writes these events, never the API.

On demand (`POST /runs/{id}/score`): workflow `eap.score_run_on_demand(run_id, tenant_id, scorer_ids)` loads those
scorers (sampling rate 1: the caller asked for them; a scorer deleted meanwhile is skipped) and the
run's output schema, then runs the same scoring step, so the events, their keys and their rules are
the ones above. Scoring a run again with a scorer writes nothing new.

LLM-judge scorers (`llm_judge`, sampled like the others) run in a workflow of their own, started
after the deterministic step: `eap.score_judges`, id `score:{run_id}:live`, so neither the answer
nor the turn's post-turn memory steps wait for a judge. On demand they run inside
`eap.score_run_on_demand`. Per scorer:

    eap.score_judge_begin        nothing to do when the scorer's event exists; a model outside the
                                 allowlist is a recorded failure; reserves the call against the tenant's
                                 daily budget (eap_run_store.score_budget; refused: a `score:skip:{id}`
                                 event); builds the prompt from the run's recorded `start` input (the
                                 processed text) and output, each cut at MAX_JUDGE_TEXT_CHARS
    eap-score-judge__model.request  the judge's model step (eap_worker.score_judge)
    eap.score_judge_record       the `score:{id}` event and the call's usage row
                                 (`score:judge:{id}`: the cost of scoring, not the run's) in one write

A judge's event carries `model_id` and `cost_usd` and, whatever the judge answered, a fixed reason:
its own reason may quote the output. A failed judge call is `passed: false`, `score: null`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from uuid import UUID

from dbos import DBOS, SetWorkflowID
from sqlalchemy import text

from eap_run_store.score_budget import JudgeBudgetStore
from eap_run_store.scorers import sampled
from eap_schemas.scorers import (
    JUDGE_KIND,
    SCORE_EVENT_TYPE,
    LlmJudgeScorer,
    judge_budget_from_env,
    judge_usage_key,
    score_event_key,
    score_skip_key,
)
from eap_worker.evaluators import PlannedEvaluator, judge_model_id, judge_prompt, output_text, score_deterministic
from eap_worker.observational import is_dbos_control_flow
from eap_worker.pricing import usage_record
from eap_worker.runtime import get_runtime
from eap_worker.score_judge import ask_score_judge

log = logging.getLogger("eap_worker.scoring")

SCORER_FAILED = "the scorer could not be applied"
# Fixed reasons of a failed check: the evaluators' own reasons may quote the output (Contains does).
FAILED_REASONS = {
    "contains": "the output does not contain the expected text",
    "regex": "the output does not match the pattern",
    "schema_valid": "the output does not match the schema",
    "field_equals": "the output field does not have the expected value",
    "max_cost": "the run cost more than the limit",
}
NEGATED_REGEX_REASON = "the output matches a pattern it must not match"
# An LLM judge's fixed reasons.
JUDGE_NOT_PASSED = "the judge did not pass the output"
JUDGE_UNSCORED = "the judge could not score the output"
JUDGE_NOT_ALLOWED = "the judge model is not allowed on this platform"
BUDGET_SKIPPED = "skipped: the daily limit of judge calls or judge cost was reached"
# The most of the run's input, and of its output, a judge is given (a bound on the judge's cost).
MAX_JUDGE_TEXT_CHARS = 24_000
TRUNCATED_MARK = "\n[truncated]"


def judge_text(value: Any) -> str:
    """The input or output as the judge reads it: text (canonical JSON if structured), bounded."""
    out = output_text(value)
    return out if len(out) <= MAX_JUDGE_TEXT_CHARS else out[:MAX_JUDGE_TEXT_CHARS] + TRUNCATED_MARK


def is_judge(scorer: dict[str, Any]) -> bool:
    return scorer["evaluator"]["kind"] == JUDGE_KIND


def in_sample(run_id: str, scorer: dict[str, Any]) -> bool:
    return sampled(run_id, scorer["id"], float(scorer.get("sampling_rate", 1)))


def score_data(scorer: dict[str, Any], outcome: Any) -> dict[str, Any] | None:
    """The `score` event data of one scorer from its CaseOutcome, None when the evaluator did not
    apply to this run."""
    base = {"scorer": scorer["name"], "scorer_id": scorer["id"]}
    if outcome.evaluator_failures:
        return {**base, "score": None, "passed": False, "reason": SCORER_FAILED}
    for table in (outcome.assertions, outcome.scores):
        for key, found in table.items():
            value = found["value"]
            if isinstance(value, bool):
                if value:
                    reason = None
                elif scorer.get("kind") == "regex" and scorer.get("negate"):
                    reason = NEGATED_REGEX_REASON
                else:
                    reason = FAILED_REASONS.get(scorer.get("kind", ""), "the check failed")
                return {**base, "score": 1.0 if value else 0.0, "passed": value, "reason": reason}
            return {**base, "score": float(value), "passed": float(value) > 0, "reason": None}
    return None


def _output_of(run: dict[str, Any]) -> Any:
    output = run.get("output")
    if run.get("output_format") == "json" and isinstance(output, str):
        try:
            return json.loads(output)
        except ValueError:
            return output
    return output


@DBOS.step(name="eap.score_run")
async def score_run_step(
    run_id: str, tenant_id: str, scorers: list[dict[str, Any]], output_schema: dict[str, Any] | None
) -> int:
    """Score the finished run with the deterministic ones of `scorers` (the link's records);
    returns the events written."""
    rt = get_runtime()
    run = await asyncio.to_thread(rt.run_store.get_run, tenant_id, UUID(run_id)) or {}
    if run.get("status") not in ("completed", "skipped") or run.get("output") is None:
        return 0
    output = _output_of(run)
    cost: str | None = None
    if any(s["evaluator"]["kind"] == "max_cost" for s in scorers):
        spent = await asyncio.to_thread(rt.run_store.recorded_cost_usd, tenant_id, UUID(run_id))
        cost = format(spent, "f")
    written = 0
    for index, scorer in enumerate(scorers):
        if is_judge(scorer) or not in_sample(run_id, scorer):
            continue
        planned = PlannedEvaluator(index, scorer["name"], scorer["evaluator"]["kind"], scorer["evaluator"])
        try:
            outcome = await score_deterministic(
                [planned], {"name": scorer["name"], "input": run.get("input")}, output,
                duration_s=None, cost_usd=cost, output_schema=output_schema,
            )
        except Exception:  # noqa: BLE001 - scoring never fails the run
            log.warning("run %s: scorer %s failed", run_id, scorer["id"])
            continue
        data = score_data(
            {**scorer, "kind": scorer["evaluator"]["kind"], "negate": bool(scorer["evaluator"].get("negate"))}, outcome
        )
        if data is None:
            continue
        result = await asyncio.to_thread(
            rt.event_log.append, tenant_id, UUID(run_id), score_event_key(scorer["id"]), SCORE_EVENT_TYPE, data
        )
        written += 1 if result[1] else 0
    return written


def _judge_fields(spec: LlmJudgeScorer) -> dict[str, Any]:
    """The scorer's evaluator as the eval judge reads it (without the scorer-only fields)."""
    return spec.model_dump(mode="json", exclude={"max_tokens"})


def _score_base(scorer: dict[str, Any]) -> dict[str, Any]:
    return {"scorer": scorer["name"], "scorer_id": scorer["id"]}


# Both judge steps are idempotent (keys, first write wins; the reservation belongs to this workflow), so a
# transient database error is retried: a lost record would leave the run's reserved call without a score.
_RETRY = {"retries_allowed": True, "max_attempts": 5, "interval_seconds": 1.0, "backoff_rate": 2.0}


@DBOS.step(name="eap.score_judge_begin", **_RETRY)
async def judge_begin_step(run_id: str, tenant_id: str, scorer: dict[str, Any]) -> dict[str, Any]:
    """Before a judge call: `{call: {model_id, prompt, max_tokens} | None, written: 0|1}`."""
    rt = get_runtime()
    owner = str(DBOS.workflow_id)

    def work() -> dict[str, Any]:
        rid, scorer_id = UUID(run_id), scorer["id"]

        def write(key: str, data: dict[str, Any]) -> dict[str, Any]:
            created = rt.event_log.append(tenant_id, rid, key, SCORE_EVENT_TYPE, data)[1]
            return {"call": None, "written": int(created)}

        nothing = {"call": None, "written": 0}
        if rt.event_log.get_event(tenant_id, rid, score_event_key(scorer_id)) is not None:
            return nothing
        run = rt.run_store.get_run(tenant_id, rid) or {}
        if run.get("status") not in ("completed", "skipped") or run.get("output") is None:
            return nothing
        failed = {**_score_base(scorer), "score": None, "passed": False}
        spec = LlmJudgeScorer.model_validate(scorer["evaluator"])
        if not rt.settings.allowed_models.allows(spec.model.provider, spec.model.name):
            return write(score_event_key(scorer_id), {**failed, "reason": JUDGE_NOT_ALLOWED})
        model_id = judge_model_id(_judge_fields(spec))
        reserved = JudgeBudgetStore(rt.engine).reserve(
            tenant_id, rid, scorer_id, model_id, owner, judge_budget_from_env()
        )
        if reserved == "taken":
            return nothing
        if reserved != "reserved":
            return write(score_skip_key(scorer_id), {**failed, "reason": BUDGET_SKIPPED, "skipped": True})
        started = rt.event_log.get_event(tenant_id, rid, "start")
        # The `start` event holds the processed input (input processors may redact the stored one).
        run_input = started.data.get("input") if started is not None else None
        prompt = judge_prompt(
            _judge_fields(spec), {"input": judge_text(run_input or "")}, judge_text(_output_of(run))
        )
        return {"call": {"model_id": model_id, "prompt": prompt, "max_tokens": spec.max_tokens}, "written": 0}

    return await asyncio.to_thread(work)


@DBOS.step(name="eap.score_judge_record", **_RETRY)
async def judge_record_step(
    run_id: str, tenant_id: str, scorer: dict[str, Any], model_id: str, verdict: dict[str, Any] | None,
    usage: dict[str, Any] | None,
) -> int:
    """The judge's `score` event and its usage row, in one write; returns the events written."""
    rt = get_runtime()
    if verdict is None:
        score, passed, reason = None, False, JUDGE_UNSCORED
    else:
        threshold = scorer["evaluator"].get("pass_threshold")
        score = float(verdict["score"])
        passed = bool(verdict["pass"]) if threshold is None else score >= float(threshold)
        reason = None if passed else JUDGE_NOT_PASSED
    row, cost = None, None
    if usage is not None:
        row, fields = usage_record(judge_usage_key(scorer["id"]), usage)
        cost = fields["cost_usd"]
    data = {
        **_score_base(scorer), "score": score, "passed": passed, "reason": reason, "model_id": model_id,
        "cost_usd": cost,
    }
    result = await asyncio.to_thread(
        rt.event_log.append, tenant_id, UUID(run_id), score_event_key(scorer["id"]), SCORE_EVENT_TYPE, data, row
    )
    return int(result[1])


async def judge_scorers(run_id: str, tenant_id: str, scorers: list[dict[str, Any]]) -> int:
    """Judge the run with each sampled LLM-judge scorer of `scorers` (workflow-side), one after the
    other; returns the events written. A scorer whose steps fail is logged and the next one runs."""
    written = 0
    for scorer in scorers:
        if not is_judge(scorer) or not in_sample(run_id, scorer):
            continue
        try:
            begun = await judge_begin_step(run_id, tenant_id, scorer)
            written += begun["written"]
            call = begun["call"]
            if call is None:
                continue
            verdict, usage, failure = await ask_score_judge(call["model_id"], call["prompt"], call["max_tokens"])
            if failure is not None:
                log.warning("run %s: judge scorer %s failed (%s)", run_id, scorer["id"], failure)
            written += await judge_record_step(run_id, tenant_id, scorer, call["model_id"], verdict, usage)
        except Exception as exc:  # noqa: BLE001 - scoring never fails the run
            if is_dbos_control_flow(exc):
                raise
            log.warning("run %s: judge scorer %s failed (%s)", run_id, scorer["id"], type(exc).__name__)
    return written


@DBOS.workflow(name="eap.score_judges")
async def score_judges(run_id: str, tenant_id: str, scorers: list[dict[str, Any]]) -> dict[str, int]:
    """The live LLM judges of a finished run; `{written}` events."""
    return {"written": await judge_scorers(run_id, tenant_id, scorers)}


async def start_live_judges(run_id: str, tenant_id: str, scorers: list[dict[str, Any]]) -> None:
    """Start `eap.score_judges` (id `score:{run_id}:live`) for the sampled LLM judges of `scorers`,
    without waiting for it; nothing when the run is in no judge's sample."""
    judges = [s for s in scorers if is_judge(s) and in_sample(run_id, s)]
    if not judges:
        return
    with SetWorkflowID(f"score:{run_id}:live"):
        await DBOS.start_workflow_async(score_judges, run_id, tenant_id, judges)


_AGENT_SPEC = text("SELECT spec FROM agent_versions WHERE tenant_id = :t AND agent_id = :a AND version = :v")


@DBOS.step(name="eap.load_scorers")
async def load_scorers_step(run_id: str, tenant_id: str, scorer_ids: list[str]) -> dict[str, Any]:
    """`{scorers, output_schema}` for an on-demand score: the named scorers of the tenant (records as
    the link carries them, sampling rate 1; unknown ones left out) and the run's agent output schema."""
    from eap_run_store.scorers import ScorerNotFound, ScorerStore

    rt = get_runtime()
    store = ScorerStore(rt.engine)
    scorers: list[dict[str, Any]] = []
    for scorer_id in dict.fromkeys(scorer_ids):
        try:
            record = await asyncio.to_thread(store.get, tenant_id, scorer_id)
        except ScorerNotFound:
            continue
        scorers.append({"id": record.id, "name": record.name, "evaluator": record.evaluator, "sampling_rate": 1})
    run = await asyncio.to_thread(rt.run_store.get_run, tenant_id, UUID(run_id)) or {}
    spec = run.get("draft_spec")
    if spec is None and run.get("agent_id") and run.get("agent_version") is not None:
        def read() -> Any:
            with rt.engine.connect() as conn:
                row = conn.execute(
                    _AGENT_SPEC, {"t": tenant_id, "a": str(run["agent_id"]), "v": run["agent_version"]}
                ).first()
            return row[0] if row else None

        spec = await asyncio.to_thread(read)
    output = (spec or {}).get("output") if isinstance(spec, dict) else None
    schema = output.get("json_schema") if isinstance(output, dict) else None
    return {"scorers": scorers, "output_schema": schema}


@DBOS.workflow(name="eap.score_run_on_demand")
async def score_run(run_id: str, tenant_id: str, scorer_ids: list[str]) -> dict[str, int]:
    """Score a finished run with the named scorers (`POST /runs/{id}/score`); `{written}` events."""
    loaded = await load_scorers_step(run_id, tenant_id, scorer_ids)
    if not loaded["scorers"]:
        return {"written": 0}
    written = 0
    if any(not is_judge(s) for s in loaded["scorers"]):
        written = await score_run_step(run_id, tenant_id, loaded["scorers"], loaded["output_schema"])
    written += await judge_scorers(run_id, tenant_id, loaded["scorers"])
    return {"written": written}


__all__ = [
    "BUDGET_SKIPPED",
    "JUDGE_NOT_ALLOWED",
    "JUDGE_NOT_PASSED",
    "JUDGE_UNSCORED",
    "SCORER_FAILED",
    "load_scorers_step",
    "score_data",
    "score_judges",
    "score_run",
    "score_run_step",
    "start_live_judges",
]
