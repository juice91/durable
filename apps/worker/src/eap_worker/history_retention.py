"""Workflow history retention: the scheduled DBOS workflow `eap.history_retention` (docs/configuration.md,
"Workflow history").

DBOS keeps every workflow's input, step results and output until something deletes them. With
`EAP_DBOS_HISTORY_RETENTION_DAYS` set, this sweep deletes, hourly, the workflows that finished (succeeded, errored or
were cancelled) more than that many days ago, through DBOS's own `delete_workflows`. It keeps:

- every unfinished workflow (pending, enqueued, delayed, suspended, or past its recovery attempts);
- a workflow with an unfinished ancestor: a parent may still ask for its child's result;
- the workflows of a run that is not finished in the application database: the sweeps that start lost hand-offs would
  take a run without a workflow for one that never started.

The run, its events, messages and spans in the application database are untouched. Unset, `keep` or `off`: nothing is
deleted and the schedule is removed (configure every worker alike).

Durability: the days travel in the schedule's context and the cutoff is `scheduled_at - days`. Each batch is one DBOS
step; at most MAX_BATCHES batches run per tick, and what is left waits for the next one. A re-executed batch only
deletes what is left. No transaction spans two batches. Logs and results carry counts only."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from dbos import DBOS

from eap_run_store.history_scrubs import HistoryScrubStore
from eap_schemas import settings as platform_settings

from eap_worker.runtime import get_runtime

log = logging.getLogger("eap_worker.history_retention")

WORKFLOW_NAME = "eap.history_retention"
SCHEDULE_NAME = "eap.history_retention"
BATCH_STEP = "eap.history_retention.batch"
DAYS_ENV = "EAP_DBOS_HISTORY_RETENTION_DAYS"
SCHEDULE = "0 45 * * * *"  # seconds first: hourly
BATCH_SIZE = 200
MAX_BATCHES = 100  # 20 000 workflows per tick
FINISHED = ["SUCCESS", "ERROR", "CANCELLED"]
MAX_DEPTH = 100  # of a parent chain; deeper is treated as unfinished


@dataclass(frozen=True)
class HistoryRetentionConfig:
    days: int | None = None  # None: keep everything

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "HistoryRetentionConfig":
        value = platform_settings.get(DAYS_ENV, environ)
        return cls(days=value if isinstance(value, int) else None)

    def to_context(self) -> dict[str, Any]:
        return {"days": self.days}

    @staticmethod
    def days_from_context(context: Any) -> int | None:
        days = context.get("days") if isinstance(context, Mapping) else None
        return days if isinstance(days, int) and not isinstance(days, bool) and days >= 1 else None


# ------------------------------------------------------------------------------- one batch


def _run_of(workflow_id: str) -> str:
    """The run a workflow id belongs to: `{run}`, `{run}:...` or `score:{run}:...`."""
    parts = workflow_id.split(":")
    return parts[1] if parts[0] == "score" and len(parts) > 1 else parts[0]


def _under_unfinished(workflows: list[Any]) -> set[str]:
    """Of `workflows`, the ids of those with an ancestor that is not finished."""
    above = {w.workflow_id: w.parent_workflow_id for w in workflows if w.parent_workflow_id}
    blocked: set[str] = set()
    for _ in range(MAX_DEPTH):
        if not above:
            return blocked
        parents = {
            p.workflow_id: p
            for p in DBOS.list_workflows(workflow_ids=sorted(set(above.values())), load_input=False, load_output=False)
        }
        next_above: dict[str, str] = {}
        for child, parent_id in above.items():
            parent = parents.get(parent_id)
            if parent is None:
                continue  # already deleted: nobody waits there
            if parent.status not in FINISHED:
                blocked.add(child)
            elif parent.parent_workflow_id:
                next_above[child] = parent.parent_workflow_id
        above = next_above
    return blocked | set(above)


def delete_batch(cutoff_iso: str, offset: int, limit: int) -> dict[str, int]:
    """Delete what may go of one page of finished workflows created before the cutoff, oldest first, starting after the
    `offset` ones earlier batches left. Returns counts: `listed`, `deleted` and `held` (old enough, but still needed)."""
    cutoff_ms = datetime.fromisoformat(cutoff_iso).timestamp() * 1000
    page = DBOS.list_workflows(
        status=FINISHED, end_time=cutoff_iso, limit=limit, offset=offset, load_input=False, load_output=False
    )
    old = [w for w in page if (w.completed_at or w.updated_at or w.created_at or cutoff_ms) < cutoff_ms]
    unfinished = HistoryScrubStore(get_runtime().engine).unfinished_runs(sorted({_run_of(w.workflow_id) for w in old}))
    held = _under_unfinished(old) | {w.workflow_id for w in old if _run_of(w.workflow_id) in unfinished}
    doomed = [w.workflow_id for w in old if w.workflow_id not in held]
    if doomed:
        DBOS.delete_workflows(doomed)
    return {"listed": len(page), "deleted": len(doomed), "held": len(held)}


# ------------------------------------------------------------------------------- the sweep

BatchFn = Callable[[str, int, int], Mapping[str, int]]


def sweep(days: int, scheduled_at: datetime, batch: BatchFn, *, batch_size: int = BATCH_SIZE,
          max_batches: int = MAX_BATCHES) -> dict[str, Any]:
    """The workflow body: pages until one is short (done) or the bound. Counts only; `skipped` are old workflows kept."""
    at = scheduled_at.replace(tzinfo=timezone.utc) if scheduled_at.tzinfo is None else scheduled_at.astimezone(timezone.utc)
    cutoff = (at - timedelta(days=days)).isoformat()
    deleted = skipped = batches = offset = 0
    complete = False
    while batches < max_batches:
        result = batch(cutoff, offset, batch_size)
        batches += 1
        deleted += result["deleted"]
        skipped += result["held"]
        offset += result["listed"] - result["deleted"]
        if result["listed"] < batch_size:
            complete = True
            break
    return {"scheduled_at": at.isoformat(), "cutoff": cutoff, "complete": complete, "batches": batches,
            "deleted": deleted, "skipped": skipped}


@DBOS.step(name=BATCH_STEP, retries_allowed=True, max_attempts=3)
def history_retention_batch_step(cutoff_iso: str, offset: int, limit: int) -> dict[str, int]:
    return delete_batch(cutoff_iso, offset, limit)


@DBOS.workflow(name=WORKFLOW_NAME)
def history_retention(scheduled_at: datetime, context: Any) -> dict[str, Any]:
    """The scheduled sweep (DBOS passes the tick time and the schedule context)."""
    days = HistoryRetentionConfig.days_from_context(context)
    if days is None:
        return {"skipped": True}
    summary = sweep(days, scheduled_at, history_retention_batch_step)
    log.info("workflow history retention swept deleted=%d kept=%d batches=%d",
             summary["deleted"], summary["skipped"], summary["batches"])
    if not summary["complete"]:
        log.warning("workflow history retention stopped at the batch limit (%d); the next run continues", MAX_BATCHES)
    return summary


def apply_history_retention_schedule(config: HistoryRetentionConfig | None = None) -> str:
    """Register (or replace) the schedule after DBOS.launch(): `applied`, or `removed` when nothing is configured."""
    config = config or HistoryRetentionConfig.from_env()
    if config.days is None:
        if DBOS.get_schedule(SCHEDULE_NAME) is not None:
            log.info("workflow history retention not configured: schedule removed")
        DBOS.delete_schedule(SCHEDULE_NAME)
        return "removed"
    stored = DBOS.get_schedule(SCHEDULE_NAME)
    if stored is not None and stored.get("context") != config.to_context():
        log.warning("workflow history retention: the stored schedule differs from this worker's settings and is replaced")
    DBOS.apply_schedules(
        [{"schedule_name": SCHEDULE_NAME, "workflow_fn": history_retention, "schedule": SCHEDULE,
          "context": config.to_context()}]
    )
    log.info("workflow history retention scheduled: days=%d", config.days)
    return "applied"
