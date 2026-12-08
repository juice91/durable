"""The scheduled IAM link reconcile (IAM design, "Tuple drift"): the DBOS workflow `eap.iam_link_reconcile`.

A resource whose link never reached the policy engine (a failed registration, a creator that registers nothing) is
invisible to everyone until the link is added. This adds the missing links of every tenant, hourly and once when a worker
of the current release starts. It is what `python -m eap_iam_openfga.reconcile --apply` does without `--prune`: links
only, never an owner or a grant, nothing removed.

    EAP_IAM_LINK_RECONCILE_SCHEDULE   seconds-first cron (default "0 40 * * * *", hourly); `off` removes the schedule

A policy engine that keeps no links (`openaccess`) has no schedule. Every worker applies the same schedule (an upsert by
name) and DBOS runs one workflow per tick; the starts and ticks of several workers are kept from overlapping by a
database lock (`eap_run_store.link_lock`), which the loser does not wait for. Logs and results carry tenant ids, resource
kinds and counts only."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from dbos import DBOS
from sqlalchemy.engine import Engine

from eap_iam import LinkReconcilingPolicyEngine, PolicyUnavailable
from eap_run_store.iam_catalog import RunStoreCatalog
from eap_run_store.link_lock import link_reconcile_lock
from eap_schemas import settings as platform_settings

from eap_worker.cancel_reconcile import valid_cron
from eap_worker.grants import policy_engine
from eap_worker.runtime import get_runtime

log = logging.getLogger("eap_worker.link_reconcile")

WORKFLOW_NAME = "eap.iam_link_reconcile"
SCHEDULE_NAME = "eap.iam_link_reconcile"
STEP_NAME = "eap.iam_link_reconcile.run"
SCHEDULE_ENV = "EAP_IAM_LINK_RECONCILE_SCHEDULE"
DEFAULT_SCHEDULE = platform_settings.default(SCHEDULE_ENV)
OFF = "off"


class LinkReconcileConfigError(ValueError):
    def __init__(self, value: str) -> None:
        super().__init__(value)
        self.value = value

    def __str__(self) -> str:
        return f"{SCHEDULE_ENV} must be a DBOS cron expression (seconds first) or 'off', not {self.value!r}"


@dataclass(frozen=True)
class LinkReconcileConfig:
    schedule: str = DEFAULT_SCHEDULE
    off: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "LinkReconcileConfig":
        schedule = (platform_settings.get(SCHEDULE_ENV, env) or "").strip() or DEFAULT_SCHEDULE
        if schedule.lower() == OFF:
            return cls(off=True)
        if not valid_cron(schedule):
            raise LinkReconcileConfigError(schedule)
        return cls(schedule=schedule)


async def reconcile_links(engine: Engine, policy: Any) -> dict[str, Any]:
    """One pass. `{"added": {tenant: {kind: count}}}`, or `{"skipped": why}`: `no_links` (the engine keeps none) or
    `running` (another pass holds the lock)."""
    if not isinstance(policy, LinkReconcilingPolicyEngine):
        return {"skipped": "no_links"}
    with link_reconcile_lock(engine) as held:
        if not held:
            log.info("iam link reconcile skipped: another one is running")
            return {"skipped": "running"}
        added = {t: dict(kinds) for t, kinds in (await policy.reconcile_links(RunStoreCatalog(engine))).items()}
    for tenant, kinds in sorted(added.items()):
        counts = " ".join(f"{kind}={count}" for kind, count in sorted(kinds.items()))
        log.warning("iam link reconcile added missing links tenant=%s %s", tenant, counts)
    if not added:
        log.info("iam link reconcile: no link was missing")
    return {"added": added}


@DBOS.step(name=STEP_NAME)
async def link_reconcile_step() -> dict[str, Any]:
    """A failed pass is logged and left to the next one (it is additive, so nothing is half done)."""
    try:
        return await reconcile_links(get_runtime().engine, policy_engine())
    except Exception as exc:  # noqa: BLE001 - the type, or the engine's own detail (it names a call and a status)
        detail = exc.detail if isinstance(exc, PolicyUnavailable) else type(exc).__name__
        log.error("iam link reconcile failed (%s); the next run tries again", detail)
        return {"failed": detail}


@DBOS.workflow(name=WORKFLOW_NAME)
async def link_reconcile(scheduled_at: datetime, context: Any) -> dict[str, Any]:
    del scheduled_at, context  # it reads the present: a recovered run adds what is missing now
    return await link_reconcile_step()


def _keeps_links() -> bool:
    try:
        return isinstance(policy_engine(), LinkReconcilingPolicyEngine)
    except Exception as exc:  # noqa: BLE001 - scheduled anyway: each pass says what is wrong
        log.error("iam link reconcile: the policy engine is not available (%s)", type(exc).__name__)
        return True


def apply_link_reconcile_schedule(config: LinkReconcileConfig | None = None) -> str:
    """Register (or replace) the schedule after DBOS.launch() and run it once now: `applied`, or `removed` for
    EAP_IAM_LINK_RECONCILE_SCHEDULE=off and for an engine that keeps no links."""
    config = config or LinkReconcileConfig.from_env()
    if config.off or not _keeps_links():
        DBOS.delete_schedule(SCHEDULE_NAME)
        log.info("iam link reconcile not scheduled: %s", "off" if config.off else "the policy engine keeps no links")
        return "removed"
    DBOS.apply_schedules(
        [{"schedule_name": SCHEDULE_NAME, "workflow_fn": link_reconcile, "schedule": config.schedule, "context": {}}]
    )
    try:
        DBOS.trigger_schedule(SCHEDULE_NAME)
    except Exception as exc:  # noqa: BLE001 - the schedule stands; the start's pass waits for the next tick
        log.error("iam link reconcile not run at start (%s)", type(exc).__name__)
    log.info("iam link reconcile scheduled: schedule=%s", config.schedule)
    return "applied"


__all__ = [
    "SCHEDULE_NAME",
    "LinkReconcileConfig",
    "apply_link_reconcile_schedule",
    "link_reconcile",
    "reconcile_links",
]
