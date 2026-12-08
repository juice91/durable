"""The delivery of the resource link outbox: the DBOS workflow `eap.iam_link_outbox` (docs/iam.md, "Who links a new
resource").

The database records every linked resource that is inserted or deleted, whoever does it (`eap_run_store.link_outbox`).
Each tick claims the due rows, calls the policy engine with no transaction open and removes what was delivered:

    link     the resource's link to its tenant (`register_resource` with no creator: an owner is only ever written by
             the application)
    unlink   every tuple of the resource (`unregister_resource`)

Both are idempotent. The rows of one resource are delivered in order. A failed row stays and is tried again, 5 s later
and then twice as long each time, up to 10 minutes; after five failures in a row the pass ends. A row the engine cannot
hold at all (`GrantError`) is dropped, as the link reconcile skips it. Under a policy engine that keeps no links
(`openaccess`) the rows are removed without a call, so the table never grows. Logs carry the call, the status, tenant
ids, kinds and counts, never a resource id.

    EAP_IAM_LINK_OUTBOX_TICK   seconds-first cron (default "*/5 * * * * *"); `off` removes the schedule

Every worker applies the same schedule (an upsert by name) and DBOS runs one workflow per tick; ticks that overlap
never hold the same row (a lease)."""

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

from eap_iam import GrantError, LinkReconcilingPolicyEngine, PolicyUnavailable, ResourceRef
from eap_run_store.link_outbox import LINK, LinkOutboxStore, OutboxRow
from eap_schemas import settings as platform_settings

from eap_worker.cancel_reconcile import valid_cron
from eap_worker.grants import policy_engine
from eap_worker.runtime import get_runtime

log = logging.getLogger("eap_worker.link_outbox")

WORKFLOW_NAME = "eap.iam_link_outbox"
SCHEDULE_NAME = "eap.iam_link_outbox"
STEP_NAME = "eap.iam_link_outbox.deliver"
SCHEDULE_ENV = "EAP_IAM_LINK_OUTBOX_TICK"
DEFAULT_SCHEDULE = platform_settings.default(SCHEDULE_ENV)
OFF = "off"

BATCH = 100
LEASE = timedelta(seconds=60)
PASS_SECONDS = 30.0  # no new call after this, well inside the lease; the rest waits for the next tick
MAX_FAILURES_IN_A_ROW = 5
RETRY_SECONDS = 5
MAX_RETRY_SECONDS = 600


class LinkOutboxConfigError(ValueError):
    def __init__(self, value: str) -> None:
        super().__init__(value)
        self.value = value

    def __str__(self) -> str:
        return f"{SCHEDULE_ENV} must be a DBOS cron expression (seconds first) or 'off', not {self.value!r}"


@dataclass(frozen=True)
class LinkOutboxConfig:
    schedule: str = DEFAULT_SCHEDULE
    off: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "LinkOutboxConfig":
        schedule = (platform_settings.get(SCHEDULE_ENV, env) or "").strip() or DEFAULT_SCHEDULE
        if schedule.lower() == OFF:
            return cls(off=True)
        if not valid_cron(schedule):
            raise LinkOutboxConfigError(schedule)
        return cls(schedule=schedule)


def retry_delay(attempts: int) -> timedelta:
    """How long a row that has failed `attempts` times before waits after this failure."""
    return timedelta(seconds=min(RETRY_SECONDS * 2 ** min(attempts, 20), MAX_RETRY_SECONDS))


async def _tell(policy: Any, row: OutboxRow) -> str:
    resource = ResourceRef(row.kind, row.resource_id, row.tenant_id)
    if row.op == LINK:
        await policy.register_resource(resource)
        return "linked"
    await policy.unregister_resource(resource)
    return "unlinked"


class _Pass:
    def __init__(self, store: LinkOutboxStore, policy: Any) -> None:
        self.store, self.policy = store, policy
        self.keeps_links = isinstance(policy, LinkReconcilingPolicyEngine)
        self.counts: Counter[str] = Counter()
        self.failures_in_a_row = 0
        self.deadline = time.monotonic() + PASS_SECONDS

    @property
    def over(self) -> bool:
        return self.failures_in_a_row >= MAX_FAILURES_IN_A_ROW or time.monotonic() >= self.deadline

    async def batch(self, rows: list[OutboxRow]) -> None:
        if not self.keeps_links:
            await asyncio.to_thread(self.store.finish, [r.id for r in rows])
            self.counts["drained"] += len(rows)
            return
        blocked: set[tuple[str, str, str]] = set()  # resources with a failed row: their later rows wait behind it
        untried: list[int] = []
        for row in rows:
            key = (row.tenant_id, row.kind, row.resource_id)
            if key in blocked or self.over:
                untried.append(row.id)
                continue
            if not await self.deliver(row):
                blocked.add(key)
        await asyncio.to_thread(self.store.release, untried)

    async def deliver(self, row: OutboxRow) -> bool:
        try:
            done = await _tell(self.policy, row)
        except GrantError as exc:
            log.error("iam link outbox dropped a row the engine cannot hold op=%s tenant=%s kind=%s (%s)",
                      row.op, row.tenant_id, row.kind, exc.code)
            done = "dropped"
        except Exception as exc:  # noqa: BLE001 - the type, or the engine's own detail (it names a call and a status)
            detail = exc.detail if isinstance(exc, PolicyUnavailable) else type(exc).__name__
            log.error("iam link outbox could not deliver op=%s tenant=%s kind=%s (%s); it is tried again",
                      row.op, row.tenant_id, row.kind, detail)
            await asyncio.to_thread(self.store.fail, row.id, type(exc).__name__, retry_delay(row.attempts))
            self.counts["failed"] += 1
            self.failures_in_a_row += 1
            return False
        # Removed one by one: a worker that dies here repeats at most the call it was making.
        await asyncio.to_thread(self.store.finish, [row.id])
        self.counts[done] += 1
        self.failures_in_a_row = 0
        return True


async def deliver_links(engine: Engine, policy: Any) -> dict[str, int]:
    """One pass: batches until nothing is due, the pass's time is up or the engine keeps failing. Counts by what
    happened: `linked`, `unlinked`, `drained`, `dropped`, `failed`."""
    run = _Pass(LinkOutboxStore(engine), policy)
    while not run.over:
        rows = await asyncio.to_thread(run.store.claim, BATCH, LEASE)
        if not rows:
            break
        await run.batch(rows)
    return dict(run.counts)


@DBOS.step(name=STEP_NAME)
async def link_outbox_step() -> dict[str, int]:
    """A pass that fails as a whole (no engine, no database) is logged and left to the next tick: its rows stay, or
    their lease ends."""
    try:
        counts = await deliver_links(get_runtime().engine, policy_engine())
    except Exception as exc:  # noqa: BLE001 - the type only
        log.error("iam link outbox pass failed (%s); the next tick tries again", type(exc).__name__)
        return {"error": 1}
    if counts:
        log.info("iam link outbox %s", " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return counts


@DBOS.workflow(name=WORKFLOW_NAME)
async def link_outbox(scheduled_at: datetime, context: Any) -> dict[str, int]:
    del scheduled_at, context  # it reads the present: a recovered tick delivers what waits now
    return await link_outbox_step()


def apply_link_outbox_schedule(config: LinkOutboxConfig | None = None) -> str:
    """Register (or replace) the schedule after DBOS.launch(): `applied`, or `removed` for `off`. Applied under every
    policy engine: one that keeps no links still has its rows removed."""
    config = config or LinkOutboxConfig.from_env()
    if config.off:
        DBOS.delete_schedule(SCHEDULE_NAME)
        log.info("iam link outbox off: schedule removed")
        return "removed"
    DBOS.apply_schedules(
        [{"schedule_name": SCHEDULE_NAME, "workflow_fn": link_outbox, "schedule": config.schedule, "context": {}}]
    )
    log.info("iam link outbox scheduled: schedule=%s", config.schedule)
    return "applied"


__all__ = [
    "SCHEDULE_NAME",
    "LinkOutboxConfig",
    "LinkOutboxConfigError",
    "apply_link_outbox_schedule",
    "deliver_links",
    "link_outbox",
]
