"""Run subscriptions (docs/agents/run-subscriptions.md): the scheduled DBOS workflow `eap.run_subscriptions` that
starts a turn of the subscribed agent for each finished source run.

    eap.run_subscriptions.deliver   ONE step: write the ledger rows of newly finished source runs; for each
                                    subscription with one waiting, ask the API whether it may still deliver, then
                                    create the turn run (one transaction per delivery, eap_run_store.run_subscriptions)
    start (workflow body)           run_queue.start_run(agent_run, ...) per turn still to start: queued in the
                                    tenant's partition under the run queue's caps, workflow id = turn run id

- Nothing runs in the transaction that finishes a source run: the worker reads finished runs, so a run's outcome never
  depends on delivery and every way a run can end is covered.
- Exactly once: the ledger's key is (subscription, source run), the turn's run id is derived from both
  (`subscription_turn_run_id`), and DBOS starts one workflow per workflow id. A crash anywhere repeats work that
  answers "already done"; a turn created but never enqueued is found by the next tick (still `queued`, unknown to
  DBOS).
- Permission is checked before each delivery, live: the worker asks the API
  (`POST {EAP_API_INTERNAL_URL}/api/v1/internal/run-subscriptions/authorization`, with a two-minute token for that one
  subscription), which holds the membership source and its credentials: the creator's current membership and roles, a
  creating API key not revoked, and the policy engine's `run` on the agent and `read` on the source. A refusal
  disables the subscription. Anything that is not a clear answer (no URL or key, an unreachable or older API, an
  engine or membership source that fails, a malformed body) delivers nothing and leaves it waiting.

Settings (read at start and by each tick): EAP_RUN_SUBSCRIPTIONS_TICK (DBOS cron, seconds first; default every 15 s;
`off` removes the shared schedule), EAP_RUN_SUBSCRIPTION_MAX_PER_HOUR (turns one subscription may start an hour, 30),
EAP_RUN_SUBSCRIPTION_MAX_DEPTH (how many deliveries one chain of runs may pass through, 3).
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx2
from dbos import DBOS

from eap_observability import log_failure
from eap_run_store import RunSubscriptionStore
from eap_run_store.run_tokens import mint_subscription_token, subscription_signing_key
from eap_schemas.agent_run import AgentRunArgs
from eap_worker import run_queue
from eap_worker.cancel_reconcile import valid_cron
from eap_worker.control_bridge import API_URL_ENV
from eap_worker.crash import crash_point
from eap_worker.runtime import get_runtime
from eap_worker.schedule_tick import _with_workflow_status
from eap_worker.workflow import agent_run

log = logging.getLogger("eap_worker.run_subscriptions")

RUN_SUBSCRIPTIONS_WORKFLOW_NAME = "eap.run_subscriptions"
RUN_SUBSCRIPTIONS_SCHEDULE_NAME = "eap.run_subscriptions"
DELIVER_STEP = "eap.run_subscriptions.deliver"

SCHEDULE_ENV = "EAP_RUN_SUBSCRIPTIONS_TICK"
MAX_PER_HOUR_ENV = "EAP_RUN_SUBSCRIPTION_MAX_PER_HOUR"
MAX_DEPTH_ENV = "EAP_RUN_SUBSCRIPTION_MAX_DEPTH"
DEFAULT_SCHEDULE = "*/15 * * * * *"
OFF = "off"
DEFAULT_MAX_PER_HOUR = 30
DEFAULT_MAX_DEPTH = 3

AUTHORIZATION_PATH = "/api/v1/internal/run-subscriptions/authorization"
AUTHORIZATION_TIMEOUT_S = 15.0
AUTHORIZATION_UNAVAILABLE = "authorization_unavailable"

# A run that finished longer ago than this and was never seen (the workers were down) is not delivered, and a delivery
# whose conversation stayed busy this long is dropped (`expired`).
HORIZON = timedelta(days=1)
PENDING_TTL = timedelta(hours=24)
DISCOVER_LIMIT = 200
SUBSCRIPTION_LIMIT = 500
SKIPS_PER_SUBSCRIPTION = 20  # decisions one subscription may get in one tick
START_LIMIT = 200
ORPHAN_MAX_PAGES = 10


class RunSubscriptionConfigError(ValueError):
    """An invalid run subscription setting (raised before DBOS launches)."""


@dataclass(frozen=True)
class RunSubscriptionConfig:
    schedule: str = DEFAULT_SCHEDULE
    off: bool = False
    max_per_hour: int = DEFAULT_MAX_PER_HOUR
    max_depth: int = DEFAULT_MAX_DEPTH

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "RunSubscriptionConfig":
        env = os.environ if env is None else env
        schedule = (env.get(SCHEDULE_ENV) or "").strip() or DEFAULT_SCHEDULE
        limits = {
            "max_per_hour": _positive(env, MAX_PER_HOUR_ENV, DEFAULT_MAX_PER_HOUR),
            "max_depth": _positive(env, MAX_DEPTH_ENV, DEFAULT_MAX_DEPTH),
        }
        if schedule.lower() == OFF:
            return cls(off=True, **limits)
        if not valid_cron(schedule):
            raise RunSubscriptionConfigError(
                f"{SCHEDULE_ENV} must be a DBOS cron expression (seconds first) or 'off', not {schedule!r}"
            )
        return cls(schedule=schedule, **limits)


def _positive(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    if not raw.isdigit() or int(raw) < 1:
        raise RunSubscriptionConfigError(f"{name} must be a positive whole number, not {raw!r}")
    return int(raw)


class AuthorizationUnavailable(Exception):
    """Whether the subscription may deliver could not be learnt. `detail` names the step, never a credential or a body."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass(frozen=True)
class Verdict:
    refusal: str | None  # why it may no longer deliver; None: it may
    roles: tuple[str, ...]  # the current roles of the person it delivers for
    checked_at: datetime  # the subscription's updated_at that was checked


def parse_verdict(body: Any) -> Verdict:
    """The API's answer, or AuthorizationUnavailable for anything but a complete one: only `allowed: true` allows."""
    try:
        allowed, reason, roles = body["allowed"], body["reason"], body["roles"]
        checked_at = datetime.fromisoformat(body["updated_at"])
    except (KeyError, TypeError, ValueError):
        raise AuthorizationUnavailable("the answer is incomplete") from None
    refused = allowed is False and isinstance(reason, str) and bool(reason)
    if not (refused or (allowed is True and reason is None)) or not isinstance(roles, list) or not all(
        isinstance(role, str) for role in roles
    ) or checked_at.tzinfo is None:
        raise AuthorizationUnavailable("the answer is malformed")
    return Verdict(refusal=reason, roles=tuple(roles), checked_at=checked_at)


async def authorize(subscription: dict[str, Any]) -> Verdict:
    """Ask the API whether `subscription` may deliver now."""
    base = os.environ.get(API_URL_ENV, "").strip().rstrip("/")
    secret = os.environ.get("EAP_SECRETS_KEY")
    if not base or not secret:
        raise AuthorizationUnavailable(f"{API_URL_ENV} and EAP_SECRETS_KEY are not both set")
    token = mint_subscription_token(
        subscription_signing_key(secret), subscription["tenant_id"], subscription["id"]
    )
    try:
        async with httpx2.AsyncClient(timeout=AUTHORIZATION_TIMEOUT_S, trust_env=False) as client:
            response = await client.post(base + AUTHORIZATION_PATH, headers={"Authorization": f"Bearer {token}"})
        if response.status_code != 200:
            raise AuthorizationUnavailable(f"the API answered {response.status_code}")
        body = response.json()
    except AuthorizationUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - a bad URL, no connection, a timeout, a body that is not JSON
        raise AuthorizationUnavailable(type(exc).__name__) from None
    return parse_verdict(body)


def _unstarted(store: RunSubscriptionStore) -> list[dict[str, Any]]:
    """Turns created but unknown to DBOS: the ones this tick created, and any a dead tick left behind. A turn DBOS
    already has (queued behind the caps) is skipped."""
    found: list[dict[str, Any]] = []
    after = None
    for _ in range(ORPHAN_MAX_PAGES):
        page = store.unstarted_turns(horizon=HORIZON, limit=START_LIMIT, after=after)
        if not page:
            break
        known = _with_workflow_status([turn["run_id"] for turn in page])
        found += [{k: v for k, v in turn.items() if k != "started_at"} for turn in page if turn["run_id"] not in known]
        if len(found) >= START_LIMIT:
            return found[:START_LIMIT]
        after = (page[-1]["started_at"], page[-1]["run_id"])
    return found


@DBOS.step(name=DELIVER_STEP)
async def deliver_step() -> dict[str, Any]:
    """Discover finished source runs, decide the waiting deliveries and return `{"counts", "start"}`."""
    rt = get_runtime()
    config = RunSubscriptionConfig.from_env()
    store = RunSubscriptionStore(rt.engine)
    discovered = await asyncio.to_thread(
        store.discover, horizon=HORIZON, max_depth=config.max_depth, limit=DISCOVER_LIMIT
    )
    counts = {"started": 0, "skipped": discovered["skipped"], "busy": 0, "deferred": 0, "failed": 0}
    for subscription in await asyncio.to_thread(store.pending_subscriptions, SUBSCRIPTION_LIMIT):
        try:
            try:
                verdict = await authorize(subscription)
            except AuthorizationUnavailable as exc:
                counts["deferred"] += 1
                log.warning(
                    "run subscription %s not checked (%s); the next tick retries", subscription["id"], exc.detail
                )
                await asyncio.to_thread(
                    store.defer, subscription["tenant_id"], subscription["id"], AUTHORIZATION_UNAVAILABLE
                )
                continue
            for _ in range(SKIPS_PER_SUBSCRIPTION):
                outcome = await asyncio.to_thread(
                    store.deliver_next, subscription["tenant_id"], subscription["id"], refusal=verdict.refusal,
                    roles=verdict.roles, checked_at=verdict.checked_at, max_per_hour=config.max_per_hour,
                    pending_ttl=PENDING_TTL,
                )
                if outcome in counts:
                    counts[outcome] += 1
                if outcome == "started":
                    crash_point("after_run_subscription_turn")
                if outcome != "skipped":
                    break
        except Exception as exc:  # noqa: BLE001 - one subscription's failure never stops the others
            counts["failed"] += 1
            log_failure(
                log, "run subscription not delivered; the next tick retries", exc, code="run_subscription",
                tenant_id=subscription["tenant_id"],
            )
    return {"counts": counts, "start": await asyncio.to_thread(_unstarted, store)}


@DBOS.workflow(name=RUN_SUBSCRIPTIONS_WORKFLOW_NAME)
async def run_subscriptions(scheduled_at: datetime, context: Any) -> dict[str, int]:
    """The scheduled tick (DBOS passes the tick time and the schedule context)."""
    result = await deliver_step()
    if result["start"]:
        crash_point("before_run_subscription_start")
    for turn in result["start"]:
        await run_queue.start_run(
            agent_run, turn["run_id"], turn["tenant_id"],
            *AgentRunArgs(
                run_id=turn["run_id"], tenant_id=turn["tenant_id"], agent_id=turn["agent_id"],
                version=turn["version"], spec_json=turn["spec_json"], input_text=turn["input"],
            ).positional(),
        )
    counts = result["counts"]
    if any(counts.values()) or result["start"]:
        log.info("run subscriptions at %s: %s enqueued=%d", scheduled_at.isoformat(), counts, len(result["start"]))
    return counts


def apply_run_subscription_schedule(config: RunSubscriptionConfig | None = None) -> str:
    """Register (or replace) the schedule after DBOS.launch(): `applied` (an upsert by name, safe on every start and
    every worker), or `removed` for EAP_RUN_SUBSCRIPTIONS_TICK=off."""
    config = config or RunSubscriptionConfig.from_env()
    if config.off:
        DBOS.delete_schedule(RUN_SUBSCRIPTIONS_SCHEDULE_NAME)
        log.info("run subscriptions off: schedule removed")
        return "removed"
    DBOS.apply_schedules(
        [{"schedule_name": RUN_SUBSCRIPTIONS_SCHEDULE_NAME, "workflow_fn": run_subscriptions,
          "schedule": config.schedule, "context": {}}]
    )
    log.info("run subscriptions scheduled: schedule=%s", config.schedule)
    return "applied"


__all__ = [
    "RUN_SUBSCRIPTIONS_SCHEDULE_NAME",
    "RUN_SUBSCRIPTIONS_WORKFLOW_NAME",
    "AuthorizationUnavailable",
    "Verdict",
    "RunSubscriptionConfig",
    "RunSubscriptionConfigError",
    "apply_run_subscription_schedule",
    "authorize",
    "deliver_step",
    "parse_verdict",
    "run_subscriptions",
]
