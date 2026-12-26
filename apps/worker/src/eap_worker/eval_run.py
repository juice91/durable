"""Eval runs (AC.11): one DBOS workflow (`eap.eval_run`) runs an agent's test suite snapshot.

Hand-off (apps/api/src/eap_api/launcher.py `launch_eval`): the API inserts the `runs` row of kind
'eval' (RunStore.create_eval_run: `agent_id` with `agent_version` OR `draft_spec`, `eval_suite_id`,
`eval_suite_hash`, `input` = the suite snapshot's canonical JSON) and enqueues `eap.eval_run` on
the run queue (tenant partition) with workflow_id = run_id and positional args `(run_id, tenant_id,
input_json)`.

**The snapshot comes from `input_json`** (the decision AC.12's launcher note left to AC.11). DBOS
already stores the workflow's arguments, so reading the argument costs nothing more, is immutable
and is the same on every replay. Reading `runs.input` inside a step instead would store the whole
snapshot (up to ~32 MiB) a second time as that step's checkpointed output. `eap.start_eval_run`
returns the row's `eval_suite_hash`, and the workflow fails `eval_suite_mismatch` unless the
argument hashes to it, so the argument can never differ from the run's recorded suite. A row
without a hash (NULL) also fails `eval_suite_mismatch`: RunStore.create_eval_run always records it,
and the `eval` kind and the column arrived together (0015_evals), so no legitimate row lacks one.

Step layout (DBOS steps and child workflows):

    eap.start_eval_run                  the run row -> running; the agent version's spec (or the draft
                                        snapshot), the traceparent and the row's suite hash
    eap.append_event   start            run_started {kind: eval, agent_id, agent_version | draft,
                                        suite_id, suite_hash, cases, max_concurrency}
    per batch of `max_concurrency` (case, trial) pairs (snapshot order: position, then id, then trial; a
    case's trials may span batches; `trials` is 1 unless the snapshot says more):
      eap.eval_agent_archived           whether the agent is archived now (recorded, so a replay
                                        takes the same branch); when it is, see "Archived" below
      eap.eval_create_children          the batch's child agent run rows (idempotent)
      child workflows eap.agent_run     started in case order, workflow id = child run id
                                        = uuid5(EVAL_NS, f"{run_id}:{case_id}") (trial 0; a later trial t
                                        adds `:{t}`); no conversation (so no
                                        memory steps), approval_mode deny (eap.start_run: parent is eval)
      per (case, trial), in order (awaiting its child first):
        eap.eval_score                  deterministic evaluators (pydantic_evals, evaluate_async) on
                                        the child's recorded output, duration and cost
        eap-judge__model.request        per llm_judge evaluator (the judge's model step)
        eap.eval_record_case            eval_case_results row + judge usage rows + the
                                        `eval_case_result` event (key case:{case_id}, case:{case_id}:{t}
                                        for a later trial), ONE transaction
    eap.eval_aggregates                 {cases, passed, failed, errors, pass_rate, scores_avg,
                                        duration_ms_p50, cost_usd} from the recorded results
    eap.append_event   end              run_completed {output: aggregates as canonical JSON, aggregates}
    eap.finish_run                      completed (output_format json)

Determinism: children start in order and are awaited in order (the parallel-branch argument), every
decision is a pure function of the snapshot and recorded step outputs, and each case's result row
is keyed `(run_id, case_id, trial)`, written once (a replayed record step returns the first result).

A case whose agent fails (an agent error, a limit, output_invalid, ...) is `status: error` with the
child's error code; its evaluators do not run. It never fails the eval run. The eval run itself
fails only when it cannot run at all: `eval_agent_not_found`, `eval_suite_invalid`,
`eval_suite_mismatch`, or `eval_agent_archived` (below).

Archived agent (follow-up to AC.11/AC.12): archiving stops new work on an agent
(eap_api.agent_archive). A new eval run of an archived agent is refused by the API; one already
running checks `agents.archived` once per batch, before the batch's children start. When the agent
is archived, no further child run starts: `eap.eval_stop_cases` records every case not yet started
as a result with status `error`, error_code `agent_archived` and no child run (one step,
idempotent per case like `eap.eval_record_case`), and the eval run fails `eval_agent_archived`
(a partial eval is not a measurement of the version). Cases of a batch already started run to the
end and keep their results. The eval otherwise runs the version and spec pinned at creation:
archiving changes neither, so the check is only about stopping new work.

Judge (`eap-judge`): a third generic agent like `eap-moderator`, constructed at import (before
DBOS.launch()) with ResolveModelId (allowlist re-checked at call time, no fallback) and
DBOSDurability, `output_type=ToolOutput(JudgeVerdict)`, `retries=0` (one request per evaluator call,
so one usage row). Fixed instructions (`evaluators.JUDGE_INSTRUCTIONS`, version 1); the rubric,
input, output and expected output go in HTML-escaped blocks of the user prompt. Its usage is
recorded on the eval run with `request_key = judge:{case_id}:{evaluator_index}` (`judge:{case_id}:{trial}:{evaluator_index}` for a later
trial), even when its
answer did not validate (the request was billed). A failed judge call is an `evaluator_failures`
entry with the classified error code. The judge is never counted against the case's agent limits.

Crash points (eap_worker.crash): `eval_child_done` right after a case's child result is awaited
(other children of the batch may still run) and `eval_case_scored` after its scoring and judge
steps, before `eap.eval_record_case`; both filtered by `EAP_CRASH_EVENT_KEY` against
`position:{case position}` (`position:{case position}:{trial}` for a later trial).

Trials: `EvalSuiteSnapshot.trials` (1..10, default 1; cases x trials is at most 1,000, else the snapshot does
not parse and the run fails `eval_suite_invalid`). Trial 0 keeps every key, id and step argument a run
had before trials existed, so a run in flight during the upgrade replays unchanged; a later trial adds `{t}`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime
from typing import Any

from dbos import DBOS, SetWorkflowID
from pydantic import ValidationError
from pydantic_ai import Agent, ToolOutput
from pydantic_ai.capabilities import ResolveModelId
from pydantic_ai.durable_exec.dbos import DBOSDurability
from pydantic_ai.messages import ModelResponse
from pydantic_ai.settings import ModelSettings
from sqlalchemy import text

from eap_observability import log_context, log_failure, run_span, set_run_outcome
from eap_run_store import DerivedRunMismatch
from eap_run_store.evals import CaseResultWrite, EvalStore, judge_request_key
from eap_schemas.agent_run import AgentRunArgs
from eap_schemas.evals import EvalSuiteSnapshot, JudgeVerdict
from eap_schemas.run_ids import DERIVED_RUN_MISMATCH
from eap_schemas.run_options import RunOptions
from eap_worker.db_retry import DB_STEP_RETRY
from eap_worker import run_queue
from eap_worker.crash import crash_point
from eap_worker.errors import EvalRunError, RunFailure, classify
from eap_worker.evaluators import (
    JUDGE_FAILED,
    JUDGE_INSTRUCTIONS,
    CaseOutcome,
    PlannedEvaluator,
    add_verdict,
    canonical_json,
    judge_model_id,
    judge_prompt,
    plan_evaluators,
    score_deterministic,
)
from eap_worker.models import PLACEHOLDER_MODEL, make_resolver
from eap_worker.pricing import request_usage_input, usage_record
from eap_worker.runtime import get_runtime
from eap_worker.workflow import DRAFT_VERSION, _heartbeat, agent_run, append_event_step, finish_run_step

log = logging.getLogger("eap_worker")

EVAL_WORKFLOW_NAME = "eap.eval_run"
JUDGE_NAME = "eap-judge"

# Child run ids: uuid5(EVAL_NS, f"{run_id}:{case_id}") (stable across replays).
EVAL_NS = uuid.UUID("3c9e4f1a-8b2d-4e6f-a1c7-5d0e9b8f2a61")

_AGENT_ARCHIVED = text("SELECT archived FROM agents WHERE id = :a AND tenant_id = :t")

# A stopped case's error_code (eap.eval_stop_cases); the eval run then fails `eval_agent_archived`.
CASE_AGENT_ARCHIVED = "agent_archived"

_AGENT_VERSION = text(
    "SELECT spec FROM agent_versions WHERE agent_id = :a AND tenant_id = :t AND version = :v"
)


_WORKFLOW_VERSION = text(
    "SELECT id, spec FROM workflow_versions WHERE workflow_id = :w AND tenant_id = :t AND version = :v"
)
_WORKFLOW_ARCHIVED = text("SELECT archived FROM workflows WHERE id = :w AND tenant_id = :t")

# A stopped case's error_code for a workflow suite (eap.eval_stop_cases); the run then fails
# `eval_workflow_archived`.
CASE_WORKFLOW_ARCHIVED = "workflow_archived"


def eval_child_run_id(run_id: str, case_id: str, trial: int = 0) -> str:
    """The run id (and DBOS workflow id) of the agent run executing trial `trial` of case `case_id`."""
    return str(uuid.uuid5(EVAL_NS, f"{run_id}:{case_id}" if trial == 0 else f"{run_id}:{case_id}:{trial}"))


def _trial_field(trial: int) -> dict[str, int]:
    """`{"trial": t}` for a later trial, nothing for trial 0 (a step argument as it was before trials)."""
    return {"trial": trial} if trial else {}


def _crash_key(position: int, trial: int) -> str:
    return f"position:{position}" if trial == 0 else f"position:{position}:{trial}"


def _eval_store() -> EvalStore:
    return EvalStore(get_runtime().engine)


# --------------------------------------------------------------------------- the judge agent

judge: Agent[None, JudgeVerdict] = Agent(
    PLACEHOLDER_MODEL,  # placeholder; each call passes model=<the evaluator's model id>
    name=JUDGE_NAME,
    instructions=JUDGE_INSTRUCTIONS,
    output_type=ToolOutput(JudgeVerdict, name="final_result"),
    # One request per evaluator call: an answer that does not validate is a failure, never a second
    # (unrecorded) request.
    retries=0,
    model_settings=ModelSettings(max_retries=0),
    capabilities=[
        ResolveModelId(make_resolver(lambda: get_runtime().settings)),
        DBOSDurability(
            model_step_config={"retries_allowed": True, "max_attempts": 2, "interval_seconds": 1.0, "backoff_rate": 2.0},
        ),
    ],
)


async def run_judge(
    evaluator: PlannedEvaluator, case: dict[str, Any], output: Any
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, BaseException | None]:
    """One judge call (workflow-side; its model request is the DBOS step). Returns (verdict JSON or
    None, the request's usage input or None, the failure or None). Never raises an Exception."""
    model_id = judge_model_id(evaluator.spec)
    response: ModelResponse | None = None
    try:
        async with judge.iter(judge_prompt(evaluator.spec, case, output), model=model_id) as agent_run_:
            async for node in agent_run_:
                if Agent.is_call_tools_node(node):
                    response = node.model_response
        result = agent_run_.result
        verdict = result.output.model_dump(mode="json", by_alias=True) if result is not None else None
        failure: BaseException | None = None if verdict is not None else RuntimeError("no judge result")
    except Exception as exc:  # noqa: BLE001 - a judge failure is an evaluator_failures entry
        verdict, failure = None, exc
    usage = request_usage_input(model_id, response.model_name, response.usage) if response is not None else None
    return verdict, usage, failure


# --------------------------------------------------------------------------- steps


@DBOS.step(name="eap.start_eval_run", **DB_STEP_RETRY)
async def start_eval_run_step(run_id: str, tenant_id: str) -> dict[str, Any]:
    """Marks the run running. Returns {"found", "agent_id", "agent_version", "is_draft", "spec",
    "traceparent", "suite_hash"}; "found" is False when the run row, or its agent version, is not
    this tenant's eval run."""
    rt = get_runtime()

    def work() -> dict[str, Any]:
        run = rt.run_store.get_run(tenant_id, uuid.UUID(run_id))
        if run is None or run.get("kind") != "eval":
            return {"found": False}
        rt.run_store.mark_running(tenant_id, uuid.UUID(run_id))
        rt.run_store.heartbeat(tenant_id, uuid.UUID(run_id))
        if run.get("workflow_id") is not None:  # a workflow suite's run (agent_id is NULL)
            out = {
                "found": False,
                "target_kind": "workflow",
                "agent_id": None,
                "workflow_id": str(run["workflow_id"]),
                "workflow_version": run.get("workflow_version"),
                "workflow_version_id": None,
                "spec": None,
                "traceparent": run.get("traceparent"),
                "suite_hash": run.get("eval_suite_hash"),
            }
            with rt.engine.connect() as conn:
                row = conn.execute(
                    _WORKFLOW_VERSION,
                    {"w": str(run["workflow_id"]), "t": tenant_id, "v": run.get("workflow_version")},
                ).fetchone()
            if row is not None:
                out.update(found=True, spec=dict(row.spec), workflow_version_id=str(row.id))
            return out
        out = {
            "found": True,
            "target_kind": "agent",
            "agent_id": str(run["agent_id"]),
            "agent_version": run.get("agent_version"),
            "is_draft": run.get("draft_spec") is not None,
            "spec": run.get("draft_spec"),
            "traceparent": run.get("traceparent"),
            "suite_hash": run.get("eval_suite_hash"),
        }
        if run.get("agent_version") is not None:
            with rt.engine.connect() as conn:
                row = conn.execute(
                    _AGENT_VERSION, {"a": str(run["agent_id"]), "t": tenant_id, "v": run["agent_version"]}
                ).fetchone()
            out["spec"] = dict(row.spec) if row is not None else None
        if out["spec"] is None:
            out["found"] = False
        return out

    return await asyncio.to_thread(work)


@DBOS.step(name="eap.eval_create_children", **DB_STEP_RETRY)
async def create_children_step(
    run_id: str,
    tenant_id: str,
    agent_id: str,
    agent_version: int | None,
    draft_spec: dict[str, Any] | None,
    cases: list[dict[str, str]],
    traceparent: str | None,
) -> list[str]:
    """The child agent run rows of one batch (`cases`: [{id, input, trial?}]), idempotent per child id.
    Returns the child run ids in case order."""
    rt = get_runtime()

    def work() -> list[str]:
        ids: list[str] = []
        for case in cases:
            trial = case.get("trial", 0)
            child = eval_child_run_id(run_id, case["id"], trial)
            try:
                rt.run_store.create_eval_child_run(
                    tenant_id, run_id, case["id"], agent_id, agent_version, case["input"], uuid.UUID(child),
                    options=RunOptions(draft_spec=draft_spec), traceparent=traceparent, trial=trial,
                )
            except DerivedRunMismatch:
                raise EvalRunError(DERIVED_RUN_MISMATCH) from None
            ids.append(child)
        return ids

    return await asyncio.to_thread(work)


@DBOS.step(name="eap.eval_create_workflow_children", **DB_STEP_RETRY)
async def create_workflow_children_step(
    run_id: str,
    tenant_id: str,
    workflow_id: str,
    workflow_version: int,
    cases: list[dict[str, str]],
    traceparent: str | None,
) -> list[str]:
    """The child workflow run rows of one batch (`cases`: [{id, input, trial?}], the input JSON text of an
    object), idempotent per child id. Returns the child run ids in case order. Each child
    is linked to the eval run as an agent case run is (`parent_run_id`, `parent_step_id` =
    `case:{id}`, `case:{id}:{trial}` for a later trial), so cancel, cost and tree queries follow it."""
    rt = get_runtime()

    def work() -> list[str]:
        ids: list[str] = []
        for case in cases:
            trial = case.get("trial", 0)
            child = eval_child_run_id(run_id, case["id"], trial)
            try:
                rt.run_store.create_eval_workflow_child_run(
                    tenant_id, run_id, case["id"], workflow_id, workflow_version,
                    canonical_json(json.loads(case["input"])), uuid.UUID(child), traceparent=traceparent, trial=trial,
                )
            except DerivedRunMismatch:
                raise EvalRunError(DERIVED_RUN_MISMATCH) from None
            ids.append(child)
        return ids

    return await asyncio.to_thread(work)


def _duration_ms(run: dict[str, Any]) -> int | None:
    start, end = run.get("started_at") or run.get("created_at"), run.get("finished_at")
    if not isinstance(start, datetime) or not isinstance(end, datetime):
        return None
    return max(0, int(round((end - start).total_seconds() * 1000)))


@DBOS.step(name="eap.eval_agent_archived", **DB_STEP_RETRY)
async def eval_agent_archived_step(tenant_id: str, agent_id: str) -> bool:
    """Whether the eval run's agent is archived now (False for an agent row that is gone: the
    child runs then fail on their own, as before)."""
    rt = get_runtime()

    def work() -> bool:
        with rt.engine.connect() as conn:
            archived = conn.execute(_AGENT_ARCHIVED, {"a": agent_id, "t": tenant_id}).scalar_one_or_none()
        return bool(archived)

    return await asyncio.to_thread(work)


@DBOS.step(name="eap.eval_workflow_archived", **DB_STEP_RETRY)
async def eval_workflow_archived_step(tenant_id: str, workflow_id: str) -> bool:
    """Whether the eval run's workflow is archived now (False for a row that is gone: the child
    runs then fail on their own)."""
    rt = get_runtime()

    def work() -> bool:
        with rt.engine.connect() as conn:
            archived = conn.execute(_WORKFLOW_ARCHIVED, {"w": workflow_id, "t": tenant_id}).scalar_one_or_none()
        return bool(archived)

    return await asyncio.to_thread(work)


@DBOS.step(name="eap.eval_stop_cases", **DB_STEP_RETRY)
async def eval_stop_cases_step(
    run_id: str, tenant_id: str, cases: list[dict[str, Any]], error_code: str = CASE_AGENT_ARCHIVED
) -> int:
    """Record each case trial not started (`cases`: [{case_id, case_name, position, trial?}]) as status
    `error`, error_code `agent_archived`, without a child run. Idempotent per case and trial (a replay records
    nothing twice). Returns how many were recorded."""

    def work() -> int:
        store = _eval_store()
        for case in cases:
            store.record_case_result(
                tenant_id, run_id, CaseResultWrite(**case, status="error", error_code=error_code)
            )
        return len(cases)

    return await asyncio.to_thread(work)


@DBOS.step(name="eap.eval_score", **DB_STEP_RETRY)
async def eval_score_step(
    tenant_id: str,
    child_run_id: str,
    case: dict[str, Any],
    planned: list[dict[str, Any]],
    output: Any,
    output_schema: dict[str, Any] | None,
    run_evaluators: bool,
    text_contains: bool = False,
) -> dict[str, Any]:
    """The child run's recorded duration (ms) and, with `run_evaluators`, the deterministic
    evaluators' outcome (`text_contains`: `contains` reads the output's canonical JSON text, as for
    a workflow's output). Returns {"duration_ms", "outcome"}."""
    rt = get_runtime()
    child = await asyncio.to_thread(rt.run_store.get_run, tenant_id, uuid.UUID(child_run_id))
    child = child or {}
    duration_ms = _duration_ms(child)
    outcome = CaseOutcome()
    if run_evaluators:
        cost = child.get("cost_usd")
        outcome = await score_deterministic(
            [PlannedEvaluator.from_json(p) for p in planned],
            case,
            output,
            duration_s=None if duration_ms is None else duration_ms / 1000.0,
            cost_usd=None if cost is None else format(cost, "f"),
            output_schema=output_schema,
            text_contains=text_contains,
        )
    return {"duration_ms": duration_ms, "outcome": outcome.as_json()}


@DBOS.step(name="eap.eval_record_case", **DB_STEP_RETRY)
async def eval_record_case_step(
    run_id: str, tenant_id: str, result: dict[str, Any], judge_usage: list[dict[str, Any]]
) -> dict[str, Any]:
    """Record the case trial (EvalStore.record_case_result; exactly once per case and trial). `judge_usage`:
    [{"index", "usage": request_usage_input}], priced here. Returns {"status", "created"}."""

    def work() -> dict[str, Any]:
        rows = []
        for item in judge_usage:
            row, _fields = usage_record(
                judge_request_key(result["case_id"], item["index"], result.get("trial", 0)), item["usage"]
            )
            rows.append(row)
        recorded, created = _eval_store().record_case_result(
            tenant_id, run_id, CaseResultWrite(**result), judge_usage=rows
        )
        return {"status": recorded.status, "created": created}

    return await asyncio.to_thread(work)


@DBOS.step(name="eap.eval_aggregates", **DB_STEP_RETRY)
async def eval_aggregates_step(run_id: str, tenant_id: str) -> dict[str, Any]:
    return await asyncio.to_thread(_eval_store().aggregates, tenant_id, run_id)


# --------------------------------------------------------------------------- the workflow


def _batches(items: tuple[Any, ...], size: int) -> list[tuple[Any, ...]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _units(snapshot: EvalSuiteSnapshot) -> tuple[tuple[Any, int], ...]:
    """The (case, trial) pairs in execution order: case position, then id, then trial."""
    return tuple((case, trial) for case in snapshot.ordered_cases() for trial in range(snapshot.trials))


def _unit_input(case: Any, trial: int) -> dict[str, Any]:
    return {"id": str(case.id), "input": case.input, **_trial_field(trial)}


def _output_schema(spec: dict[str, Any], workflow: bool = False) -> dict[str, Any] | None:
    if workflow:
        schema = spec.get("output_schema")
        return schema if isinstance(schema, dict) else None
    output = spec.get("output")
    return output.get("json_schema") if isinstance(output, dict) else None


async def _case_result(
    run_id: str,
    tenant_id: str,
    snapshot: EvalSuiteSnapshot,
    case: Any,
    trial: int,
    child: str,
    handle: Any,
    output_schema: dict[str, Any] | None,
    workflow: bool = False,
) -> None:
    """Await one case trial's child, score it, run its judges and record it. A workflow child's output is
    its canonical JSON text: scored as the parsed value (`equals_expected`, `field_equals`), with
    `contains` and `regex` on the text."""
    case_json = case.model_dump(mode="json")
    planned = plan_evaluators(snapshot.evaluators, case.evaluators)
    try:
        result = await handle.get_result()
    except Exception as exc:  # noqa: BLE001 - e.g. a cancelled child: the case is an error
        failure = classify(exc)
        result = {"status": "failed", "error_code": failure.code}
    crash_point("eval_child_done", event_key=_crash_key(case.position, trial))
    completed = result.get("status") in ("completed", "skipped")  # a skipped workflow run has its output too
    output = None
    if completed:
        if workflow:
            raw = result.get("output")
            output = json.loads(raw) if isinstance(raw, str) else raw
        else:
            output = result["output_json"] if result.get("output_json") is not None else result.get("output")
    if workflow:
        scored = await eval_score_step(
            tenant_id, child, case_json, [p.as_json() for p in planned], output, output_schema, completed, True
        )
    else:
        scored = await eval_score_step(
            tenant_id, child, case_json, [p.as_json() for p in planned], output, output_schema, completed
        )
    outcome = CaseOutcome.from_json(scored["outcome"])
    judge_usage: list[dict[str, Any]] = []
    if completed:
        for evaluator in planned:
            if not evaluator.is_judge:
                continue
            verdict, usage, failure = await run_judge(evaluator, case_json, output)
            if usage is not None:
                judge_usage.append({"index": evaluator.index, "usage": usage})
            if verdict is not None:
                add_verdict(outcome, evaluator, verdict)
            else:
                code = classify(failure).code if failure is not None else "internal_error"
                outcome.add_failure(evaluator, failure, JUDGE_FAILED, error_code=code)
    crash_point("eval_case_scored", event_key=_crash_key(case.position, trial))
    if completed:
        status = "passed" if outcome.passed() else "failed"
        error_code = None
    else:
        status = "error"
        error_code = str(result.get("error_code") or "internal_error")
    await eval_record_case_step(
        run_id,
        tenant_id,
        {
            "case_id": str(case.id),
            **_trial_field(trial),
            "case_name": case.name,
            "position": case.position,
            "status": status,
            "child_run_id": child,
            "output": output,
            **outcome.as_json(),
            "duration_ms": scored["duration_ms"],
            "error_code": error_code,
        },
        judge_usage,
    )


async def _run_workflow_cases(
    run_id: str, tenant_id: str, link: dict[str, Any], snapshot: EvalSuiteSnapshot
) -> None:
    """The cases of a workflow suite: batches of `max_concurrency` child workflow runs (one per case
    trial), started in order and awaited in order, each scored on its final output."""
    from eap_worker.workflow_run import workflow_run  # workflow_run imports run_judge from here

    spec: dict[str, Any] = link["spec"]
    output_schema = _output_schema(spec, workflow=True)
    batches = _batches(_units(snapshot), snapshot.max_concurrency)
    for index, batch in enumerate(batches):
        if await eval_workflow_archived_step(tenant_id, link["workflow_id"]):
            remaining = [unit for later in batches[index:] for unit in later]
            await eval_stop_cases_step(
                run_id, tenant_id,
                [
                    {"case_id": str(c.id), "case_name": c.name, "position": c.position, **_trial_field(t)}
                    for c, t in remaining
                ],
                CASE_WORKFLOW_ARCHIVED,
            )
            raise EvalRunError("eval_workflow_archived")
        children = await create_workflow_children_step(
            run_id, tenant_id, link["workflow_id"], int(link["workflow_version"]),
            [_unit_input(c, t) for c, t in batch], link.get("traceparent"),
        )
        handles = []
        for (case, _trial), child in zip(batch, children):
            run_queue.link_child(child, run_id)
            with SetWorkflowID(child):
                handles.append(
                    await DBOS.start_workflow_async(
                        workflow_run, child, tenant_id, link["workflow_version_id"], canonical_json(json.loads(case.input))
                    )
                )
        for (case, trial), child, handle in zip(batch, children, handles):
            await _case_result(run_id, tenant_id, snapshot, case, trial, child, handle, output_schema, workflow=True)


async def _run_cases(
    run_id: str, tenant_id: str, link: dict[str, Any], snapshot: EvalSuiteSnapshot
) -> None:
    if link.get("target_kind") == "workflow":
        await _run_workflow_cases(run_id, tenant_id, link, snapshot)
        return
    spec: dict[str, Any] = link["spec"]
    spec_json = json.dumps(spec)
    draft = bool(link.get("is_draft"))
    version = DRAFT_VERSION if draft else int(link["agent_version"])
    output_schema = _output_schema(spec)
    batches = _batches(_units(snapshot), snapshot.max_concurrency)
    for index, batch in enumerate(batches):
        if await eval_agent_archived_step(tenant_id, link["agent_id"]):
            remaining = [unit for later in batches[index:] for unit in later]
            await eval_stop_cases_step(
                run_id, tenant_id,
                [
                    {"case_id": str(c.id), "case_name": c.name, "position": c.position, **_trial_field(t)}
                    for c, t in remaining
                ],
            )
            raise EvalRunError("eval_agent_archived")
        children = await create_children_step(
            run_id, tenant_id, link["agent_id"], None if draft else version, spec if draft else None,
            [_unit_input(c, t) for c, t in batch], link.get("traceparent"),
        )
        handles = []
        for (case, _trial), child in zip(batch, children):
            run_queue.link_child(child, run_id)
            with SetWorkflowID(child):
                handles.append(
                    await DBOS.start_workflow_async(
                        agent_run,
                        *AgentRunArgs(
                            run_id=child, tenant_id=tenant_id, agent_id=link["agent_id"], version=version,
                            spec_json=spec_json, input_text=case.input,
                        ).positional(),
                    )
                )
        for (case, trial), child, handle in zip(batch, children, handles):
            await _case_result(run_id, tenant_id, snapshot, case, trial, child, handle, output_schema)


@DBOS.workflow(name=EVAL_WORKFLOW_NAME)
async def eval_run(run_id: str, tenant_id: str, input_json: str) -> dict[str, Any]:
    with log_context(tenant_id=tenant_id, run_id=run_id):
        link = await start_eval_run_step(run_id, tenant_id)
    is_workflow = link.get("target_kind") == "workflow"
    with run_span(
        run_id, tenant_id, str(link.get("agent_id") or ""),
        (link.get("workflow_version") or 0) if is_workflow else (link.get("agent_version") or DRAFT_VERSION),
        traceparent=link.get("traceparent"),
    ) as span:
        span.set_attribute("eap.run_kind", "eval")
        if is_workflow:
            span.set_attribute("eap.workflow_id", str(link.get("workflow_id") or ""))
        log.info(
            "eval run %s started: tenant=%s %s=%s", run_id, tenant_id,
            "workflow" if is_workflow else "agent", link.get("workflow_id") if is_workflow else link.get("agent_id"),
        )
        result = await _eval_body(run_id, tenant_id, input_json, link)
        set_run_outcome(span, result["status"], result.get("error_code"))
        log.info("eval run %s %s", run_id, result["status"])
        return result


async def _eval_body(run_id: str, tenant_id: str, input_json: str, link: dict[str, Any]) -> dict[str, Any]:
    snapshot: EvalSuiteSnapshot | None = None
    try:
        snapshot = EvalSuiteSnapshot.model_validate_json(input_json)
    except ValidationError:
        snapshot = None
    is_workflow = link.get("target_kind") == "workflow"
    if is_workflow:
        started: dict[str, Any] = {
            "kind": "eval", "workflow_id": link.get("workflow_id"), "workflow_version": link.get("workflow_version"),
        }
    else:
        started = {"kind": "eval", "agent_id": link.get("agent_id")}
        if link.get("is_draft"):
            started["draft"] = True
        else:
            started["agent_version"] = link.get("agent_version")
    if snapshot is not None:
        started.update(
            suite_id=str(snapshot.suite_id), suite_hash=snapshot.suite_hash(), cases=len(snapshot.cases),
            max_concurrency=snapshot.max_concurrency,
        )
        if snapshot.trials > 1:  # an event of a one-trial run is as it was before trials
            started["trials"] = snapshot.trials
    await append_event_step(run_id, tenant_id, "start", "run_started", started)
    heartbeat = asyncio.create_task(_heartbeat(run_id, tenant_id))
    try:
        if not link.get("found"):
            raise EvalRunError("eval_workflow_not_found" if is_workflow else "eval_agent_not_found")
        if snapshot is None:
            from eap_schemas.evals import EvalSuiteInvalid

            raise EvalSuiteInvalid("the run input is not a suite snapshot")
        # Fail closed: every eval run row records its hash at creation (RunStore.create_eval_run;
        # the `eval` kind and the column were added together in 0015_evals, so no older eval run
        # exists). A row without one was not made by that path and is never run unchecked.
        if link.get("suite_hash") is None or link["suite_hash"] != snapshot.suite_hash():
            raise EvalRunError("eval_suite_mismatch")
        await _run_cases(run_id, tenant_id, link, snapshot)
        aggregates = await eval_aggregates_step(run_id, tenant_id)
    except Exception as exc:  # noqa: BLE001 - every eval run failure ends with a durable run_failed
        failure: RunFailure = classify(exc)
        log_failure(
            log, "eval run failed", exc, code=failure.code, error_type=failure.error_type,
            run_id=run_id, tenant_id=tenant_id,
        )
        heartbeat.cancel()
        await append_event_step(
            run_id, tenant_id, "end", "run_failed",
            {"status": failure.status, "error": failure.error, "error_code": failure.code},
        )
        await finish_run_step(run_id, tenant_id, failure.status, None, failure.error)
        return {"status": failure.status, "error": failure.error, "error_code": failure.code}
    finally:
        heartbeat.cancel()
    output = canonical_json(aggregates)
    await append_event_step(run_id, tenant_id, "end", "run_completed", {"output": output, "aggregates": aggregates})
    await finish_run_step(run_id, tenant_id, "completed", output, None, output_format="json")
    return {"status": "completed", "output": output, "aggregates": aggregates}


__all__ = [
    "EVAL_NS",
    "CASE_AGENT_ARCHIVED",
    "CASE_WORKFLOW_ARCHIVED",
    "EVAL_WORKFLOW_NAME",
    "JUDGE_NAME",
    "eval_child_run_id",
    "eval_run",
    "judge",
    "run_judge",
]
