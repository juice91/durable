"""The daily budget of live LLM-judge scorers (no table of its own).

A judge call is reserved before it is made, as the run event `score:call:{scorer_id}` (type
`score_judge_requested`, data `{scorer_id, model_id, owner}`). The tenant's rows of that type since
UTC midnight are the calls the budget counts (index ix_execution_events_tenant_type_ts); the cost is
the sum of the tenant's recorded `score:judge:` usage rows since then. Counting and reserving are one
transaction under a per-tenant advisory lock, so concurrent runs cannot pass the call limit. The cost
limit looks at recorded cost: calls still in flight are not in it yet, and a model without a price
adds nothing to it (the call limit still holds)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from eap_run_store.store import ExecutionEventModel, RunModelRequestModel, append_event_in_session
from eap_schemas.scorers import SCORING_USAGE_PREFIX, JudgeBudget, score_call_key

JUDGE_CALL_EVENT_TYPE = "score_judge_requested"
Reservation = Literal["reserved", "taken", "calls_exhausted", "cost_exhausted"]

_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended('eap.score_budget:' || :t, 0))")


@dataclass(frozen=True)
class JudgeUsageToday:
    calls: int
    cost_usd: Decimal


def day_start(now: datetime | None = None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def _today_in_session(session, tenant_id: str, now: datetime | None) -> JudgeUsageToday:
    since = day_start(now)
    e, q = ExecutionEventModel, RunModelRequestModel
    calls = session.execute(
        select(func.count()).select_from(e).where(
            e.tenant_id == tenant_id, e.type == JUDGE_CALL_EVENT_TYPE, e.ts >= since
        )
    ).scalar_one()
    cost = session.execute(
        select(func.coalesce(func.sum(q.cost_usd), 0)).where(
            q.tenant_id == tenant_id, q.created_at >= since,
            q.request_key.startswith(SCORING_USAGE_PREFIX, autoescape=True),
        )
    ).scalar_one()
    return JudgeUsageToday(int(calls), Decimal(cost))


class JudgeBudgetStore:
    def __init__(self, engine) -> None:
        self.Session = sessionmaker(bind=engine)

    def today(self, tenant_id: str, now: datetime | None = None) -> JudgeUsageToday:
        """The tenant's reserved judge calls and recorded judge cost since UTC midnight."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        with self.Session() as session:
            return _today_in_session(session, tenant_id, now)

    def reserve(
        self, tenant_id: str, run_id: UUID | str, scorer_id: str, model_id: str, owner: str,
        budget: JudgeBudget, now: datetime | None = None,
    ) -> Reservation:
        """Reserve the judge call of (run, scorer) for `owner` (a workflow id).

        `reserved`: the call is the owner's to make (now, or by an earlier execution of the same
        step); `taken`: another owner holds it; `calls_exhausted` / `cost_exhausted`: the daily budget
        is used up and nothing was written. RunNotFound for another tenant's run."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        key = score_call_key(scorer_id)
        with self.Session() as session:
            session.execute(_LOCK, {"t": tenant_id})
            held = session.execute(
                select(ExecutionEventModel.data).where(
                    ExecutionEventModel.tenant_id == tenant_id, ExecutionEventModel.run_id == str(run_id),
                    ExecutionEventModel.event_key == key,
                )
            ).scalar_one_or_none()
            if held is not None:
                return "reserved" if held.get("owner") == owner else "taken"
            used = _today_in_session(session, tenant_id, now)
            if used.calls >= budget.daily_calls:
                return "calls_exhausted"
            if budget.daily_cost_usd is not None and used.cost_usd >= budget.daily_cost_usd:
                return "cost_exhausted"
            append_event_in_session(
                session, tenant_id, run_id, key, JUDGE_CALL_EVENT_TYPE,
                {"scorer_id": scorer_id, "model_id": model_id, "owner": owner},
            )
            session.commit()
            return "reserved"


__all__ = ["JUDGE_CALL_EVENT_TYPE", "JudgeBudgetStore", "JudgeUsageToday", "Reservation", "day_start"]
