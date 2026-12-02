"""Stranded runs: the scheduled DBOS workflow `eap.stranded_runs` that launches the recorded runs whose hand-off was
lost and finishes the runs whose workflow is gone.

A run's status is written by its own workflow. When that workflow ends without writing it (a database outage that
outlasted the step retries of eap_worker.db_retry, an error DBOS records as ERROR and never recovers, a workflow that
passed its recovery attempts, was cancelled from outside, or never existed because its hand-off died) the row stays
unfinished for ever: it blocks its conversation and a draining deploy. This sweep compares the two:

    eap.stranded_runs.find       the unfinished runs, quiet (no change, no heartbeat) for the grace period, whose DBOS
                                 workflow is ERROR, CANCELLED or MAX_RECOVERY_ATTEMPTS_EXCEEDED for that long, or has
                                 been absent for the longer missing grace
    eap.stranded_runs.finish     per run: ask DBOS again, close what a knowledge base ingest or source sync run left
                                 open, then RunStore.finish_stranded (guarded, audited, `needs_attention` while a side
                                 effect's outcome is unknown)

Before a run counts as absent, the sweep starts it (the run row is the outbox). A run an API request recorded and then
lost the hand-off of (the API died between the commit and the enqueue) is `queued` with no DBOS workflow. Once it has
been quiet for EAP_STRANDED_RUNS_HANDOFF_GRACE_SECONDS, and until the missing grace closes it, the sweep launches it as
recorded, what a client's retry with the same run id does (eap_worker.run_handoff; the workflow id is the run id, so a
retry, a second worker or a second tick attaches to the one workflow):

    eap.stranded_runs.find_unhanded   the candidates (eap_run_store.handoff_relaunch): `queued`, no parent, no schedule,
                                      no cancel request, kind agent, workflow, tool, eval or kb_ingest, attempts left,
                                      no DBOS workflow, and not a run another sweep starts
    eap.stranded_runs.relaunch        per run, under the run's row lock: write the attempt's audit row
                                      (`run.handoff_relaunch`), then enqueue

At most EAP_STRANDED_RUNS_HANDOFF_LIMIT runs per tick and EAP_STRANDED_RUNS_HANDOFF_ATTEMPTS attempts per run (a failed
enqueue waits one grace for the next). A run that is still absent after the attempts, or that is not covered (a source
sync run, a child run, a run whose agent or workflow version is gone), is finished as before, once the missing grace
has passed: the last resort.

Never touched: a run whose workflow is PENDING, ENQUEUED, DELAYED, SUSPENDED or SUCCESS; a run that changed or sent a
heartbeat within the grace; a cancel the cancel reconciler finishes; an absent child run while its parent is
unfinished (a parent creates child rows before it starts them); an absent run another sweep still starts (a schedule's,
an external client's, a run subscription's or an agent message's turn).

- Every worker applies the same schedule (an upsert by name), and DBOS runs one workflow per tick across workers. Two
  finishes of one run write one `end` (the run-row lock), so a repeated or concurrent tick is harmless.
- The configuration travels in the schedule's context.

Settings (eap_schemas.settings; read when the worker applies the schedule):
- EAP_STRANDED_RUNS_SCHEDULE: a DBOS cron, seconds first (default `30 * * * * *`); `off` removes the schedule.
- EAP_STRANDED_RUNS_GRACE_SECONDS (300): how long an ended workflow and its run must have been quiet.
- EAP_STRANDED_RUNS_MISSING_GRACE_SECONDS (900): the same for a run DBOS knows nothing about.
- EAP_STRANDED_RUNS_LIMIT (100): most runs finished per tick, oldest first.
- EAP_STRANDED_RUNS_HANDOFF_GRACE_SECONDS (60): how long a recorded run must be quiet, and the wait between two launch
  attempts of one run; EAP_STRANDED_RUNS_HANDOFF_ATTEMPTS (3; 0 turns the launch off);
  EAP_STRANDED_RUNS_HANDOFF_LIMIT (20): most runs launched per tick.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from dbos import DBOS

from eap_observability import log_failure
from eap_run_store import RUN_STRANDED_CODE, TERMINAL_RUN_STATUSES, AgentMessageStore, RunSubscriptionStore
from eap_run_store.external_access import ExternalAccessStore
from eap_run_store.handoff_relaunch import HandoffStore
from eap_run_store.kb_sources import SyncStore
from eap_run_store.knowledge import KnowledgeStore
from eap_schemas import settings as platform_settings
from eap_worker.cancel_reconcile import valid_cron
from eap_worker.db_retry import DB_STEP_RETRY
from eap_worker.run_handoff import hand_off
from eap_worker.run_subscriptions import HORIZON
from eap_worker.runtime import get_runtime
from eap_worker.schedule_tick import orphaned_scheduled_runs

log = logging.getLogger("eap_worker.stranded_runs")

STRANDED_WORKFLOW_NAME = "eap.stranded_runs"
STRANDED_SCHEDULE_NAME = "eap.stranded_runs"
FIND_STEP = "eap.stranded_runs.find"
FINISH_STEP = "eap.stranded_runs.finish"
FIND_UNHANDED_STEP = "eap.stranded_runs.find_unhanded"
RELAUNCH_STEP = "eap.stranded_runs.relaunch"

SCHEDULE_ENV = "EAP_STRANDED_RUNS_SCHEDULE"
GRACE_ENV = "EAP_STRANDED_RUNS_GRACE_SECONDS"
MISSING_GRACE_ENV = "EAP_STRANDED_RUNS_MISSING_GRACE_SECONDS"
LIMIT_ENV = "EAP_STRANDED_RUNS_LIMIT"
HANDOFF_GRACE_ENV = "EAP_STRANDED_RUNS_HANDOFF_GRACE_SECONDS"
HANDOFF_ATTEMPTS_ENV = "EAP_STRANDED_RUNS_HANDOFF_ATTEMPTS"
HANDOFF_LIMIT_ENV = "EAP_STRANDED_RUNS_HANDOFF_LIMIT"
DEFAULT_SCHEDULE = platform_settings.default(SCHEDULE_ENV)
DEFAULT_GRACE_SECONDS = platform_settings.default(GRACE_ENV)
DEFAULT_MISSING_GRACE_SECONDS = platform_settings.default(MISSING_GRACE_ENV)
DEFAULT_LIMIT = platform_settings.default(LIMIT_ENV)
DEFAULT_HANDOFF_GRACE_SECONDS = platform_settings.default(HANDOFF_GRACE_ENV)
DEFAULT_HANDOFF_ATTEMPTS = platform_settings.default(HANDOFF_ATTEMPTS_ENV)
DEFAULT_HANDOFF_LIMIT = platform_settings.default(HANDOFF_LIMIT_ENV)
OFF = "off"

DEAD_STATUSES = ("ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED")
ABSENT = "ABSENT"
PAGE = 500
MAX_PAGES = 200  # a tick looks at no more than this many pages of unfinished runs
HEALER_LIMIT = 1000


class StrandedRunsConfigError(ValueError):
    """EAP_STRANDED_RUNS_SCHEDULE is not a cron (raised before DBOS launches or recovers anything)."""

    def __init__(self, value: str):
        super().__init__(value)
        self.value = value

    def __str__(self) -> str:
        return f"{SCHEDULE_ENV} must be a DBOS cron expression (seconds first) or 'off', not {self.value!r}"


@dataclass(frozen=True)
class StrandedRunsConfig:
    schedule: str = DEFAULT_SCHEDULE
    grace_seconds: int = DEFAULT_GRACE_SECONDS
    missing_grace_seconds: int = DEFAULT_MISSING_GRACE_SECONDS
    limit: int = DEFAULT_LIMIT
    off: bool = False
    handoff_grace_seconds: int = DEFAULT_HANDOFF_GRACE_SECONDS
    handoff_attempts: int = DEFAULT_HANDOFF_ATTEMPTS
    handoff_limit: int = DEFAULT_HANDOFF_LIMIT

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "StrandedRunsConfig":
        schedule = str(platform_settings.get(SCHEDULE_ENV, env)).strip()
        if schedule.lower() == OFF:
            return cls(off=True)
        if not valid_cron(schedule):
            raise StrandedRunsConfigError(schedule)
        return cls(
            schedule=schedule,
            grace_seconds=platform_settings.get(GRACE_ENV, env),
            missing_grace_seconds=platform_settings.get(MISSING_GRACE_ENV, env),
            limit=platform_settings.get(LIMIT_ENV, env),
            handoff_grace_seconds=platform_settings.get(HANDOFF_GRACE_ENV, env),
            handoff_attempts=platform_settings.get(HANDOFF_ATTEMPTS_ENV, env),
            handoff_limit=platform_settings.get(HANDOFF_LIMIT_ENV, env),
        )

    def to_context(self) -> dict[str, Any]:
        return {
            "grace_seconds": self.grace_seconds,
            "missing_grace_seconds": self.missing_grace_seconds,
            "limit": self.limit,
            "handoff_grace_seconds": self.handoff_grace_seconds,
            "handoff_attempts": self.handoff_attempts,
            "handoff_limit": self.handoff_limit,
        }

    @classmethod
    def from_context(cls, context: Any) -> "StrandedRunsConfig":
        """The tick's configuration from its schedule context; defaults for a malformed one."""
        given = context if isinstance(context, Mapping) else {}
        return cls(**{
            name: value for name in (
                "grace_seconds", "missing_grace_seconds", "limit", "handoff_grace_seconds", "handoff_limit"
            )
            if isinstance(value := given.get(name), int) and value >= 1
        }, **{  # a recorded tick has none of the hand-off keys: its defaults; 0 attempts is a valid setting
            name: value for name in ("handoff_attempts",)
            if isinstance(value := given.get(name), int) and not isinstance(value, bool) and value >= 0
        })


# --------------------------------------------------------------------------- reading


def _workflows(run_ids: list[str]) -> dict[str, Any]:
    """The DBOS workflow of each run (its id is the run id); a run without one is absent from the answer."""
    found = DBOS.list_workflows(workflow_ids=run_ids, load_input=False, load_output=False)
    return {w.workflow_id: w for w in found}


def _quiet_seconds(workflow: Any) -> float:
    return time.time() - (workflow.updated_at or workflow.created_at or 0) / 1000.0


def _started_by_a_sweep() -> set[str]:
    """Queued runs without a workflow that another sweep still hands to DBOS (each skips the ones DBOS knows)."""
    engine = get_runtime().engine
    waiting = [
        *orphaned_scheduled_runs(datetime.now(timezone.utc)),
        *ExternalAccessStore(engine).unstarted_runs(timedelta(0), HEALER_LIMIT),
        *RunSubscriptionStore(engine).unstarted_turns(horizon=HORIZON, limit=HEALER_LIMIT),
        *AgentMessageStore(engine).unstarted_turns(limit=HEALER_LIMIT),
    ]
    return {str(run["run_id"]) for run in waiting}


# --------------------------------------------------------------------------- steps


@DBOS.step(name=FIND_STEP, **DB_STEP_RETRY)
def find_stranded_step(grace_seconds: int, missing_grace_seconds: int, limit: int) -> list[dict[str, str]]:
    """The stranded runs, oldest first: `[{tenant_id, run_id, reason}]`, `reason` a DEAD_STATUSES value or ABSENT."""
    store = get_runtime().run_store
    shortest = timedelta(seconds=min(grace_seconds, missing_grace_seconds))
    found: list[dict[str, str]] = []
    started_elsewhere: set[str] | None = None
    after = None
    for _ in range(MAX_PAGES):
        page = store.find_stranded_candidates(shortest, PAGE, after)
        if not page:
            break
        workflows = _workflows([run["run_id"] for run in page])
        for run in page:
            workflow = workflows.get(run["run_id"])
            if workflow is None:
                if run["parent_unfinished"] or run["quiet_seconds"] < missing_grace_seconds:
                    continue
                if started_elsewhere is None:
                    started_elsewhere = _started_by_a_sweep()
                if run["run_id"] in started_elsewhere:
                    continue
                reason = ABSENT
            elif workflow.status in DEAD_STATUSES and min(run["quiet_seconds"], _quiet_seconds(workflow)) >= grace_seconds:
                reason = workflow.status
            else:
                continue
            found.append({"tenant_id": run["tenant_id"], "run_id": run["run_id"], "reason": reason})
            if len(found) >= limit:
                return found
        after = (page[-1]["created_at"], page[-1]["run_id"])
    return found


@DBOS.step(name=FIND_UNHANDED_STEP, **DB_STEP_RETRY)
def find_unhanded_step(
    handoff_grace_seconds: int, missing_grace_seconds: int, attempts: int, limit: int
) -> list[dict[str, str]]:
    """The recorded runs whose hand-off was lost, oldest first: `[{tenant_id, run_id}]`. A queued run DBOS knows (a
    queue backlog) is not one, nor is one another sweep starts."""
    if attempts < 1 or handoff_grace_seconds >= missing_grace_seconds:
        return []
    store = HandoffStore(get_runtime().engine)
    grace, until = timedelta(seconds=handoff_grace_seconds), timedelta(seconds=missing_grace_seconds)
    found: list[dict[str, str]] = []
    started_elsewhere: set[str] | None = None
    after = None
    for _ in range(MAX_PAGES):
        page = store.find_unhanded(grace, until, attempts, PAGE, after)
        if not page:
            break
        known = _workflows([run["run_id"] for run in page])
        for run in page:
            if run["run_id"] in known:
                continue
            if started_elsewhere is None:
                started_elsewhere = _started_by_a_sweep()
            if run["run_id"] in started_elsewhere:
                continue
            found.append({"tenant_id": run["tenant_id"], "run_id": run["run_id"]})
            if len(found) >= limit:
                return found
        after = (page[-1]["created_at"], page[-1]["run_id"])
    return found


@DBOS.step(name=RELAUNCH_STEP)
def relaunch_step(
    tenant_id: str, run_id: str, handoff_grace_seconds: int, missing_grace_seconds: int, attempts: int
) -> str | None:
    """Launch one recorded run: `launched`, `failed` (DBOS refused the enqueue; the attempt is counted and the next one
    waits a grace), or None when it is no longer a candidate (DBOS has a workflow now, it ended, was cancelled, or its
    attempts are used). Asked again here: a client's retry may have started it since `find`."""
    if _workflows([run_id]).get(run_id) is not None:
        return None
    handoff = HandoffStore(get_runtime().engine).claim_relaunch(
        tenant_id, run_id, grace=timedelta(seconds=handoff_grace_seconds),
        until=timedelta(seconds=missing_grace_seconds), max_attempts=attempts,
    )
    if handoff is None:
        return None
    try:
        hand_off(handoff)
    except Exception as exc:  # noqa: BLE001 - type and code only: the error can quote the DBOS URL or the payload
        log_failure(log, "run hand-off relaunch failed", exc, code="handoff_relaunch", run_id=run_id, tenant_id=tenant_id)
        return "failed"
    return "launched"


def _close_knowledge_work(tenant_id: str, run: dict[str, Any]) -> None:
    """What a stranded ingest or source sync run would have recorded when it failed, so the document, the reindex or
    the sync is not left in progress. Each write is guarded, so a repeat changes nothing."""
    engine = get_runtime().engine
    run_id = str(run["id"])
    error = f"{RUN_STRANDED_CODE}: the ingest run ended without finishing"
    if run["kind"] == "kb_ingest":
        KnowledgeStore(engine).fail_unfinished_ingest(
            tenant_id, str(run.get("knowledge_base_id")), run.get("input") or "", error
        )
    elif run["kind"] == "kb_source_sync":
        syncs = SyncStore(engine)
        sync = syncs.get_by_run(tenant_id, run_id)
        if sync is not None and sync.status == "running":
            syncs.finish(
                tenant_id, run_id, "failed", counters=sync.counters, bounded_errors=sync.bounded_errors,
                completed_at=datetime.now(timezone.utc),
            )


@DBOS.step(name=FINISH_STEP, **DB_STEP_RETRY)
def finish_stranded_step(tenant_id: str, run_id: str, grace_seconds: int) -> str | None:
    """Finish one stranded run; the status written, or None when it turned out to be live or already finished."""
    store = get_runtime().run_store
    workflow = _workflows([run_id]).get(run_id)  # asked again: it may have been resumed or started since `find`
    if workflow is not None and workflow.status not in DEAD_STATUSES:
        return None
    reason = ABSENT if workflow is None else workflow.status
    run = store.get_run(tenant_id, UUID(run_id))
    if run is None or run["status"] in TERMINAL_RUN_STATUSES:
        return None
    # Before the run's own write: a crash between the two leaves the run unfinished, so the next tick does both again.
    _close_knowledge_work(tenant_id, run)
    return store.finish_stranded(tenant_id, run_id, quiet_for=timedelta(seconds=grace_seconds), reason=reason)


# --------------------------------------------------------------------------- the workflow


def _relaunch_lost_handoffs(config: StrandedRunsConfig) -> dict[str, int]:
    """Launch the recorded runs whose hand-off was lost (appended after the finish loop, so a tick recorded by an earlier
    version replays unchanged). One run's failure never stops the others."""
    counts = {"relaunched": 0, "relaunch_failed": 0}
    try:
        lost = find_unhanded_step(
            config.handoff_grace_seconds, config.missing_grace_seconds, config.handoff_attempts, config.handoff_limit
        )
    except Exception as exc:  # noqa: BLE001 - the finish loop's work stands; the next tick looks again
        log.warning("lost hand-offs not looked up (%s); the next tick retries", type(exc).__name__)
        return counts
    for item in lost:
        try:
            outcome = relaunch_step(
                item["tenant_id"], item["run_id"], config.handoff_grace_seconds, config.missing_grace_seconds,
                config.handoff_attempts,
            )
        except Exception as exc:  # noqa: BLE001 - the next tick retries
            counts["relaunch_failed"] += 1
            log.warning("run %s not relaunched (%s); the next tick retries", item["run_id"], type(exc).__name__)
            continue
        if outcome == "launched":
            counts["relaunched"] += 1
            log.warning("run %s was recorded but never handed over; launched as recorded", item["run_id"])
        elif outcome == "failed":
            counts["relaunch_failed"] += 1
    return counts


@DBOS.workflow(name=STRANDED_WORKFLOW_NAME)
def stranded_runs(scheduled_at: datetime, context: Any) -> dict[str, int]:
    """The scheduled sweep (DBOS passes the tick time and the schedule context). Deterministic on replay: the run list
    is the `find` step's recorded output. One run's failure never stops the others."""
    config = StrandedRunsConfig.from_context(context)
    found = find_stranded_step(config.grace_seconds, config.missing_grace_seconds, config.limit)
    counts = {"found": len(found), "finished": 0, "failed": 0}
    for item in found:
        grace = config.missing_grace_seconds if item["reason"] == ABSENT else config.grace_seconds
        try:
            status = finish_stranded_step(item["tenant_id"], item["run_id"], grace)
        except Exception as exc:  # noqa: BLE001 - the next tick retries
            counts["failed"] += 1
            log.warning("stranded run %s not finished (%s); the next tick retries", item["run_id"], type(exc).__name__)
            continue
        if status is not None:
            counts["finished"] += 1
            log.warning("stranded run %s (workflow %s) finished as %s", item["run_id"], item["reason"], status)
    counts.update(_relaunch_lost_handoffs(config))
    if found or counts["relaunched"] or counts["relaunch_failed"]:
        log.info("stranded runs at %s: %s", scheduled_at.isoformat(), counts)
    return counts


def apply_stranded_runs_schedule(config: StrandedRunsConfig | None = None) -> str:
    """Register (or replace) the schedule after DBOS.launch(): `applied`, or `removed` for `off`."""
    config = config or StrandedRunsConfig.from_env()
    if config.off:
        DBOS.delete_schedule(STRANDED_SCHEDULE_NAME)
        log.info("stranded runs off: schedule removed")
        return "removed"
    DBOS.apply_schedules([{
        "schedule_name": STRANDED_SCHEDULE_NAME, "workflow_fn": stranded_runs,
        "schedule": config.schedule, "context": config.to_context(),
    }])
    log.info(
        "stranded runs scheduled: schedule=%s grace=%ds missing_grace=%ds limit=%d handoff_grace=%ds attempts=%d",
        config.schedule, config.grace_seconds, config.missing_grace_seconds, config.limit,
        config.handoff_grace_seconds, config.handoff_attempts,
    )
    return "applied"


__all__ = [
    "ABSENT",
    "DEAD_STATUSES",
    "STRANDED_SCHEDULE_NAME",
    "STRANDED_WORKFLOW_NAME",
    "StrandedRunsConfig",
    "StrandedRunsConfigError",
    "apply_stranded_runs_schedule",
    "find_stranded_step",
    "find_unhanded_step",
    "finish_stranded_step",
    "relaunch_step",
    "stranded_runs",
]
