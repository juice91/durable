"""Scrub on forget: the scheduled DBOS workflow `eap.history_scrub` (docs/configuration.md, "Workflow history").

Forgetting a person's memory, and deleting a conversation, record the affected runs in the transaction that removes the
text (`eap_run_store.history_scrubs`). Each tick claims the due rows and removes the same text from the runs' DBOS
history (`eap_worker.workflow_payloads`):

    memory   the results of the steps that can hold memory text (`eap_worker.history_steps`)
    all      every payload of the run's workflows

A run with an unfinished workflow (its post-turn memory work, a scoring) is left as it is and tried again, 30 s later
and then twice as long each time, up to an hour; so is a scrub that failed. A scrub is idempotent. Logs and results
carry counts and codes only.

    EAP_FORGET_SCRUBS_WORKFLOW_HISTORY   on by default; `0` removes the recorded rows without touching any history
    EAP_WORKFLOW_HISTORY_SCRUB_TICK      seconds-first cron (default every 30 s); `off` removes the schedule, and the
                                         rows wait"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from dbos import DBOS
from sqlalchemy.engine import Engine

from eap_run_store.history_scrubs import HistoryScrubStore, ScrubRow
from eap_schemas import settings as platform_settings

from eap_worker import workflow_payloads
from eap_worker.cancel_reconcile import valid_cron
from eap_worker.runtime import get_runtime

log = logging.getLogger("eap_worker.history_scrub")

WORKFLOW_NAME = "eap.history_scrub"
SCHEDULE_NAME = "eap.history_scrub"
STEP_NAME = "eap.history_scrub.pass"
ENABLED_ENV = "EAP_FORGET_SCRUBS_WORKFLOW_HISTORY"
SCHEDULE_ENV = "EAP_WORKFLOW_HISTORY_SCRUB_TICK"
DEFAULT_SCHEDULE = platform_settings.default(SCHEDULE_ENV)
OFF = "off"

BATCH = 100
LEASE = timedelta(minutes=2)
PASS_SECONDS = 25.0  # no new row after this; the rest waits for the next tick
RETRY_SECONDS = 30
MAX_RETRY_SECONDS = 3600
ACTIVE_CODE = "workflow_active"


class HistoryScrubConfigError(ValueError):
    def __init__(self, value: str) -> None:
        super().__init__(value)
        self.value = value

    def __str__(self) -> str:
        return f"{SCHEDULE_ENV} must be a DBOS cron expression (seconds first) or 'off', not {self.value!r}"


@dataclass(frozen=True)
class HistoryScrubConfig:
    schedule: str = DEFAULT_SCHEDULE
    off: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "HistoryScrubConfig":
        platform_settings.get(ENABLED_ENV, env)  # a bad value fails the start
        schedule = (platform_settings.get(SCHEDULE_ENV, env) or "").strip() or DEFAULT_SCHEDULE
        if schedule.lower() == OFF:
            return cls(off=True)
        if not valid_cron(schedule):
            raise HistoryScrubConfigError(schedule)
        return cls(schedule=schedule)


def retry_delay(attempts: int) -> timedelta:
    return timedelta(seconds=min(RETRY_SECONDS * 2 ** min(attempts, 20), MAX_RETRY_SECONDS))


def _one(store: HistoryScrubStore, payloads: Any, row: ScrubRow, workflow_ids: list[str] | None) -> str:
    try:
        outcome = payloads.scrub(row.run_id, row.scope, workflow_ids)
    except Exception as exc:  # noqa: BLE001 - the type only: a database error can quote the payload
        log.error("workflow history scrub failed (%s) tenant=%s run=%s; it is tried again",
                  type(exc).__name__, row.tenant_id, row.run_id)
        store.defer(row.id, type(exc).__name__, retry_delay(row.attempts))
        return "failed"
    if outcome == workflow_payloads.ACTIVE:
        store.defer(row.id, ACTIVE_CODE, retry_delay(row.attempts))
    else:
        store.finish([row.id])
    return outcome


def _scrub_pending(engine: Engine, payloads: Any) -> dict[str, int]:
    store = HistoryScrubStore(engine)
    enabled = platform_settings.get(ENABLED_ENV)
    counts: Counter[str] = Counter()
    deadline = time.monotonic() + PASS_SECONDS
    while time.monotonic() < deadline:
        rows = store.claim(BATCH, LEASE)
        if not rows:
            break
        if not enabled:
            store.finish([row.id for row in rows])
            counts["discarded"] += len(rows)
            continue
        try:
            derived = payloads.derived({row.run_id for row in rows})
        except Exception as exc:  # noqa: BLE001 - the type only; the leases end and the rows are tried again
            log.error("workflow history scrub could not read the system database (%s)", type(exc).__name__)
            counts["failed"] += len(rows)
            for row in rows:
                store.defer(row.id, type(exc).__name__, retry_delay(row.attempts))
            break
        for row in rows:  # one past the pass's time keeps its lease, which ends before it matters
            if time.monotonic() >= deadline:
                break
            counts[_one(store, payloads, row, derived.get(row.run_id))] += 1
    return dict(counts)


async def scrub_pending(engine: Engine, payloads: Any) -> dict[str, int]:
    """One pass over the due rows. Counts by what happened: `scrubbed`, `active`, `failed`, `discarded`."""
    return await asyncio.to_thread(_scrub_pending, engine, payloads)


@DBOS.step(name=STEP_NAME)
async def history_scrub_step() -> dict[str, int]:
    """A pass that fails as a whole is logged and left to the next tick: its rows stay."""
    try:
        counts = await scrub_pending(get_runtime().engine, workflow_payloads.from_runtime())
    except Exception as exc:  # noqa: BLE001 - the type only
        log.error("workflow history scrub pass failed (%s); the next tick tries again", type(exc).__name__)
        return {"error": 1}
    if counts:
        log.info("workflow history scrub %s", " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return counts


@DBOS.workflow(name=WORKFLOW_NAME)
async def history_scrub(scheduled_at: datetime, context: Any) -> dict[str, int]:
    del scheduled_at, context  # it reads the present: a recovered tick scrubs what waits now
    return await history_scrub_step()


def apply_history_scrub_schedule(config: HistoryScrubConfig | None = None) -> str:
    """Register (or replace) the schedule after DBOS.launch(): `applied`, or `removed` for `off`."""
    config = config or HistoryScrubConfig.from_env()
    if config.off:
        DBOS.delete_schedule(SCHEDULE_NAME)
        log.info("workflow history scrub off: schedule removed")
        return "removed"
    DBOS.apply_schedules(
        [{"schedule_name": SCHEDULE_NAME, "workflow_fn": history_scrub, "schedule": config.schedule, "context": {}}]
    )
    log.info("workflow history scrub scheduled: schedule=%s", config.schedule)
    return "applied"


__all__ = [
    "SCHEDULE_NAME", "HistoryScrubConfig", "HistoryScrubConfigError", "apply_history_scrub_schedule", "history_scrub",
    "scrub_pending",
]
