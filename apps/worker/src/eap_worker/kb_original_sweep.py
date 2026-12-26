"""Knowledge base originals no row names are deleted after a while: the scheduled DBOS workflow
`eap.kb_original_sweep` (docs/knowledge/originals.md).

    EAP_KB_ORIGINAL_RETENTION_DAYS  days a blob stays after the last row naming it is gone (default 30)
    EAP_KB_ORIGINAL_SWEEP_SCHEDULE  seconds-first cron (default "0 45 3 * * *", daily 03:45 UTC);
                                    `off` removes the shared schedule (nothing is deleted)

The originals are not in database backups, so the days must cover the age of any backup that may be restored.
The bookkeeping and the rules are `eap_run_store.kb_originals`: one step marks the keys no row names, then
batches delete those marked for longer than the retention, one transaction per key. A key that fails is left
for the next run and does not stop the others. Bounded: at most MAX_BATCHES batches of BATCH_SIZE keys a run.
Logs and the result carry counts only (the checkpoints hold keys, which name tenants: operator-only).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any

from dbos import DBOS
from sqlalchemy import Engine

from eap_blob_store.originals import delete_original
from eap_observability.redaction import log_failure
from eap_run_store.kb_originals import OriginalLedger
from eap_schemas import settings as platform_settings

from eap_worker.attachment_retention import as_utc
from eap_worker.attachments import blob_store
from eap_worker.runtime import get_runtime

log = logging.getLogger("eap_worker.kb_original_sweep")

WORKFLOW_NAME = "eap.kb_original_sweep"
SCHEDULE_NAME = "eap.kb_original_sweep"
MARK_STEP = "eap.kb_original_sweep.mark"
BATCH_STEP = "eap.kb_original_sweep.batch"

DAYS_ENV = "EAP_KB_ORIGINAL_RETENTION_DAYS"
SCHEDULE_ENV = "EAP_KB_ORIGINAL_SWEEP_SCHEDULE"
BATCH_SIZE = 100
MAX_BATCHES = 100  # 10 000 blobs per run
OFF = "off"


def delete_batch(engine: Engine, cutoff: datetime, after: list[str] | None, limit: int) -> dict[str, Any]:
    """One batch of keys unnamed since before `cutoff`, each deleted in its own transaction.
    Returns counts and `next`, the cursor after the last key listed."""
    ledger = OriginalLedger(engine)
    cursor = None if after is None else (after[0], after[1], datetime.fromisoformat(after[2]))
    page = ledger.expired(cutoff, limit=limit, after=cursor)
    deleted = failures = 0
    delete = partial(delete_original, blob_store())
    for tenant, key, _ in page:
        try:
            deleted += ledger.delete_expired(tenant, key, cutoff, delete) == "deleted"
        except Exception as exc:  # noqa: BLE001 - one key must not stop the others; the next run tries it again
            failures += 1
            log_failure(log, "knowledge base original delete failed", exc, code="kb_original_delete_failed",
                        tenant_id=tenant)
    last = None if not page else [page[-1][0], page[-1][1], page[-1][2].isoformat()]
    return {"listed": len(page), "deleted": deleted, "failures": failures, "next": last}


def sweep(
    days: int, scheduled_at: datetime, mark: Callable[[str], Any], batch: Callable[[str, list[str] | None], dict[str, Any]],
) -> dict[str, Any]:
    """The workflow body. `mark` takes the tick time, `batch` the cutoff and the cursor."""
    at = as_utc(scheduled_at)
    cutoff = (at - timedelta(days=days)).isoformat()
    mark(at.isoformat())
    deleted = failures = batches = 0
    after = None
    complete = False
    while batches < MAX_BATCHES:
        result = batch(cutoff, after)
        batches += 1
        deleted += result["deleted"]
        failures += result["failures"]
        after = result["next"]
        if result["listed"] < BATCH_SIZE:
            complete = True
            break
    return {"cutoff": cutoff, "complete": complete, "batches": batches, "deleted": deleted, "failures": failures}


def sweep_once(engine: Engine, *, days: int, scheduled_at: datetime) -> dict[str, Any]:
    """One sweep without DBOS (tests, and an operator's shell)."""
    return sweep(
        days, scheduled_at,
        lambda at: OriginalLedger(engine).mark(datetime.fromisoformat(at)),
        lambda cutoff, after: delete_batch(engine, datetime.fromisoformat(cutoff), after, BATCH_SIZE),
    )


@DBOS.step(name=MARK_STEP, retries_allowed=True, max_attempts=3)
def mark_step(at_iso: str) -> dict[str, int]:
    """Marks with the clock of the step when it is later than the tick (a recovered run), so the retention
    never starts before the key was really seen without a row."""
    at = max(datetime.fromisoformat(at_iso), datetime.now(timezone.utc))
    unnamed, named = OriginalLedger(get_runtime().engine).mark(at)
    return {"unnamed": unnamed, "named_again": named}


@DBOS.step(name=BATCH_STEP, retries_allowed=True, max_attempts=3)
def batch_step(cutoff_iso: str, after: list[str] | None) -> dict[str, Any]:
    return delete_batch(get_runtime().engine, datetime.fromisoformat(cutoff_iso), after, BATCH_SIZE)


@DBOS.workflow(name=WORKFLOW_NAME)
def kb_original_sweep(scheduled_at: datetime, context: Any) -> dict[str, Any]:
    days = context.get("days") if isinstance(context, dict) else None
    if not isinstance(days, int) or isinstance(days, bool) or days < 1:
        days = int(platform_settings.get(DAYS_ENV))
    summary = sweep(days, scheduled_at, mark_step, batch_step)
    log.info("knowledge base originals swept deleted=%d failures=%d batches=%d",
             summary["deleted"], summary["failures"], summary["batches"])
    if not summary["complete"]:
        log.warning("knowledge base original sweep stopped at the batch limit; the next run continues")
    return summary


def apply_kb_original_sweep_schedule() -> str:
    """Register (or replace) the schedule after DBOS.launch(); `off` deletes the shared schedule."""
    schedule = str(platform_settings.get(SCHEDULE_ENV)).strip()
    days = int(platform_settings.get(DAYS_ENV))
    if schedule.lower() == OFF:
        DBOS.delete_schedule(SCHEDULE_NAME)
        log.info("knowledge base original sweep off: schedule removed")
        return "removed"
    DBOS.apply_schedules([{
        "schedule_name": SCHEDULE_NAME, "workflow_fn": kb_original_sweep, "schedule": schedule,
        "context": {"days": days},
    }])
    log.info("knowledge base original sweep scheduled: schedule=%s retention_days=%d", schedule, days)
    return "applied"
