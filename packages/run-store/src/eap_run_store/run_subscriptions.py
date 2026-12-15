"""Run subscriptions (0049_run_subscriptions): the tables and `RunSubscriptionStore`.

A subscription names a conversation and the runs to watch (a workflow, or one of its schedules). Delivery is an
outbox the worker reads: nothing happens in the transaction that finishes a run, so a run's outcome never depends on
it.

    discover        every finished run of an enabled subscription's source that has no ledger row gets one:
                    `pending`, or `skipped` (an eval case, a loop, the depth cap)
    deliver_next    one pending row, under the subscription's row lock: check the target, then, in ONE transaction,
                    create the turn run, mark the row `started`, add the event to the source run and the audit row
    unstarted_turns started turns whose run is still queued: the caller hands each to the orchestrator

The ledger's primary key (subscription, source run) and the turn run id (`subscription_turn_run_id`) make a delivery
happen once, however often any of these is repeated.

A run is finished when it has its `end` event (a failed hand-off, which a retry can revive, has none). A run the turn
of a subscription led to (a workflow it ran as a tool, or started over the control plane) carries that delivery's
chain of conversations: it never wakes a conversation in the chain, and the chain is at most `max_depth` long.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    func,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_run_store.actor import RunActor
from eap_run_store.audit import AuditEntry, add_in_session as audit_in_session
from eap_run_store.store import (
    RunModel,
    Base,
    ConversationNotFound,
    RunStore,
    TurnInProgress,
    append_event_in_session,
)
from eap_schemas import AgentSpec
from eap_schemas.request_context import RequestContextError, validate_request_context
from eap_schemas.run_ids import DERIVED_RUN_MISMATCH
from eap_schemas.agent_messages import event_key, notice_id
from eap_schemas.run_subscriptions import (
    SUBSCRIPTION_STATUSES,
    child_subscription_id,
    subscription_turn_input,
    subscription_turn_run_id,
)

PENDING, STARTED, SKIPPED = "pending", "started", "skipped"
SUBSCRIPTION_RESOURCE = "run_subscription"
# The origin of a run an agent run started over the control plane (eap_api.mcp_control: the Architect's bridge).
CONTROL_PLANE_PRINCIPAL = "run:architect-run:"
MAX_ANCESTORS = 32
_CREATOR_FIELDS = frozenset({"created_by", "creator_kind", "creator_subject", "creator_key_id"})


class RunSubscriptionModel(Base):
    __tablename__ = "run_subscriptions"

    id: Mapped[str] = mapped_column(PG_UUID(as_uuid=False))
    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    conversation_id: Mapped[str] = mapped_column(String, nullable=False)
    agent_id: Mapped[str] = mapped_column(String, nullable=False)
    workflow_id: Mapped[str | None] = mapped_column(String, nullable=True)  # None: the source is a child run
    schedule_id: Mapped[str | None] = mapped_column(PG_UUID(as_uuid=False), nullable=True)
    # 0054: the background child whose end wakes the conversation, and the agent or workflow it runs.
    source_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    source_agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    source_workflow_id: Mapped[str | None] = mapped_column(String, nullable=True)
    on_statuses: Mapped[list] = mapped_column(JSONB, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    disabled_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    # Who created it (the principal), and who is checked again before each delivery: a person's subject (their
    # roles are asked for then, never stored here) and an API key's id.
    created_by: Mapped[str] = mapped_column(Text, nullable=False)
    creator_kind: Mapped[str] = mapped_column(String, nullable=False)
    creator_subject: Mapped[str] = mapped_column(Text, nullable=False)
    creator_key_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # Only runs that finish after this are delivered: set at creation, and again when it is enabled or `on` changes.
    active_since: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

    __table_args__ = (
        PrimaryKeyConstraint("id", name="run_subscriptions_pkey"),
        CheckConstraint(
            "jsonb_typeof(on_statuses) = 'array' AND on_statuses <> '[]'::jsonb AND on_statuses <@ "
            "'[\"completed\", \"failed\", \"skipped\", \"cancelled\"]'::jsonb",
            name="ck_run_subscriptions_on_statuses",
        ),
        Index("ix_run_subscriptions_tenant_created", "tenant_id", "created_at"),
        Index(
            "ix_run_subscriptions_source_run", "tenant_id", "source_run_id",
            postgresql_where=text("source_run_id IS NOT NULL"),
        ),
        Index(
            "uq_run_subscriptions_workflow", "tenant_id", "conversation_id", "workflow_id", unique=True,
            postgresql_where=text("schedule_id IS NULL"),
        ),
        Index(
            "uq_run_subscriptions_schedule", "tenant_id", "conversation_id", "schedule_id", unique=True,
            postgresql_where=text("schedule_id IS NOT NULL"),
        ),
    )


class RunSubscriptionDeliveryModel(Base):
    __tablename__ = "run_subscription_deliveries"

    subscription_id: Mapped[str] = mapped_column(PG_UUID(as_uuid=False))
    source_run_id: Mapped[str] = mapped_column(String)
    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    conversation_id: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)  # the source run's, as a subscription names it
    state: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str | None] = mapped_column(String, nullable=True)
    turn_run_id: Mapped[str] = mapped_column(String, nullable=False)
    depth: Mapped[int] = mapped_column(Integer, nullable=False)
    chain: Mapped[list] = mapped_column(JSONB, nullable=False)  # the conversations woken along the way, this one last
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    source_finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

    __table_args__ = (
        PrimaryKeyConstraint("subscription_id", "source_run_id", name="run_subscription_deliveries_pkey"),
        CheckConstraint("state IN ('pending', 'started', 'skipped')", name="ck_run_subscription_deliveries_state"),
        Index("ix_run_subscription_deliveries_source", "tenant_id", "source_run_id"),
        Index("ix_run_subscription_deliveries_turn", "tenant_id", "turn_run_id"),
        Index(
            "ix_run_subscription_deliveries_pending", "subscription_id", "source_finished_at",
            postgresql_where=text("state = 'pending'"),
        ),
        Index(
            "ix_run_subscription_deliveries_started", "subscription_id", "started_at",
            postgresql_where=text("state = 'started'"),
        ),
    )


class SubscriptionExists(ValueError):
    """The conversation already subscribes to this source."""

    def __init__(self, existing_id: str | None = None):
        super().__init__("the conversation already subscribes to this source")
        self.existing_id = existing_id


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _subscription(row: RunSubscriptionModel) -> dict[str, Any]:
    return {
        "id": str(row.id), "tenant_id": row.tenant_id, "conversation_id": row.conversation_id,
        "agent_id": row.agent_id, "workflow_id": row.workflow_id,
        "schedule_id": None if row.schedule_id is None else str(row.schedule_id), "on": list(row.on_statuses),
        "enabled": row.enabled, "disabled_reason": row.disabled_reason, "created_by": row.created_by,
        "creator_kind": row.creator_kind, "creator_subject": row.creator_subject,
        "creator_key_id": row.creator_key_id, "created_at": row.created_at, "updated_at": row.updated_at,
        "source_run_id": row.source_run_id, "source_agent_id": row.source_agent_id,
        "source_workflow_id": row.source_workflow_id,
    }


def _delivery(row: RunSubscriptionDeliveryModel) -> dict[str, Any]:
    return {
        "subscription_id": str(row.subscription_id), "source_run_id": row.source_run_id,
        "conversation_id": row.conversation_id, "status": row.status, "state": row.state, "reason": row.reason,
        # The turn exists only once the delivery started.
        "turn_run_id": row.turn_run_id if row.state == STARTED else None, "depth": row.depth,
        "attempts": row.attempts, "source_finished_at": row.source_finished_at, "started_at": row.started_at,
        "created_at": row.created_at,
    }


def subscribe_to_child_in_session(
    session, tenant_id: str, *, conversation_id: str, agent_id: str, child_run_id: str, child_agent_id: str | None,
    child_workflow_id: str | None, on_behalf_of: str | None, key_id: str | None, principal: str,
) -> None:
    """The subscription a background child gets with it: its parent conversation is woken for every way its thread's
    runs end, with the parent's authority, checked again before each delivery. Idempotent (one id per child). It is
    the platform's own: the subscription CRUD does not show it."""
    kind, subject = ("user", on_behalf_of) if on_behalf_of else ("api_key", key_id) if key_id else (
        "service", principal.partition(":")[2] or principal
    )
    now = _now()
    session.execute(
        insert(RunSubscriptionModel)
        .values(
            id=str(child_subscription_id(child_run_id)), tenant_id=tenant_id, conversation_id=str(conversation_id),
            agent_id=str(agent_id), workflow_id=None, schedule_id=None, source_run_id=str(child_run_id),
            source_agent_id=None if child_agent_id is None else str(child_agent_id),
            source_workflow_id=None if child_workflow_id is None else str(child_workflow_id),
            on_statuses=list(SUBSCRIPTION_STATUSES), enabled=True, created_by=principal, creator_kind=kind,
            creator_subject=subject, creator_key_id=key_id, active_since=now - timedelta(seconds=1), created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing()
    )


# Finished runs (they have their `end` event) of enabled subscriptions' sources that have no ledger row yet. The status
# is the run's, as a subscription names it: a cancelled run is `cancelled` whatever status it ended with.
_CANDIDATES = text(
    """
    SELECT * FROM (
        SELECT s.id::text AS subscription_id, s.tenant_id, s.conversation_id, s.on_statuses, r.id AS run_id,
               r.finished_at,
               CASE WHEN e.data->>'error_code' = 'run_cancelled' THEN 'cancelled'
                    WHEN r.status IN ('failed', 'needs_attention') THEN 'failed'
                    ELSE r.status END AS status
        FROM run_subscriptions s
        JOIN runs r ON r.tenant_id = s.tenant_id AND r.workflow_id = s.workflow_id AND r.kind = 'workflow'
             AND r.finished_at IS NOT NULL AND r.finished_at > GREATEST(s.active_since, CAST(:horizon AS timestamptz))
             AND (s.schedule_id IS NULL OR r.schedule_id = s.schedule_id)
        JOIN execution_events e ON e.tenant_id = r.tenant_id AND e.run_id = r.id AND e.event_key = 'end'
        WHERE s.enabled AND (CAST(:tenant AS text) IS NULL OR s.tenant_id = :tenant)
          AND r.status IN ('completed', 'failed', 'needs_attention', 'skipped')
          AND NOT EXISTS (SELECT 1 FROM run_subscription_deliveries d
                          WHERE d.subscription_id = s.id AND d.source_run_id = r.id)
    ) AS finished
    WHERE jsonb_exists(finished.on_statuses, finished.status)
    ORDER BY finished.finished_at, finished.run_id
    LIMIT :limit
    """
)
# The same for a child's subscription: the child's own run, and the turns a message started in its conversation. A
# child cancelled because its parent was cancelled tells nobody (whoever stopped the parent does not want it woken).
_CHILD_CANDIDATES = text(
    """
    SELECT * FROM (
        SELECT s.id::text AS subscription_id, s.tenant_id, s.conversation_id, s.on_statuses, r.id AS run_id,
               r.finished_at,
               CASE WHEN e.data->>'error_code' = 'run_cancelled' THEN 'cancelled'
                    WHEN r.status IN ('failed', 'needs_attention') THEN 'failed'
                    ELSE r.status END AS status,
               e.data->>'error_code' = 'run_cancelled' AND EXISTS (
                   SELECT 1 FROM execution_events pe WHERE pe.tenant_id = l.tenant_id AND pe.run_id = l.parent_run_id
                       AND pe.event_key = 'end' AND pe.data->>'error_code' = 'run_cancelled') AS parent_cancelled
        FROM run_subscriptions s
        JOIN agent_links l ON l.tenant_id = s.tenant_id AND l.child_run_id = s.source_run_id
        JOIN runs r ON r.tenant_id = s.tenant_id AND (
                 r.id = s.source_run_id OR r.id IN (
                     SELECT m.delivered_run_id FROM agent_messages m
                     WHERE m.tenant_id = s.tenant_id AND m.child_run_id = s.source_run_id AND m.kind = 'send'
                       AND m.delivered_request IS NULL AND m.delivered_run_id IS NOT NULL))
             AND r.finished_at IS NOT NULL AND r.finished_at > GREATEST(s.active_since, CAST(:horizon AS timestamptz))
        JOIN execution_events e ON e.tenant_id = r.tenant_id AND e.run_id = r.id AND e.event_key = 'end'
        WHERE s.enabled AND s.source_run_id IS NOT NULL AND (CAST(:tenant AS text) IS NULL OR s.tenant_id = :tenant)
          AND r.status IN ('completed', 'failed', 'needs_attention', 'skipped')
          AND NOT EXISTS (SELECT 1 FROM run_subscription_deliveries d
                          WHERE d.subscription_id = s.id AND d.source_run_id = r.id)
    ) AS finished
    WHERE jsonb_exists(finished.on_statuses, finished.status)
    ORDER BY finished.finished_at, finished.run_id
    LIMIT :limit
    """
)
_ANCESTOR = text(
    "SELECT kind, conversation_id, parent_run_id, principal FROM runs WHERE tenant_id = :t AND id = :i"
)
_SOURCE = text(
    """
    SELECT r.id, r.status, r.output, r.error, r.started_at, r.finished_at, r.cost_usd, r.workflow_id, r.schedule_id,
           e.data->>'error_code' AS error_code, w.name AS workflow_name, sch.name AS schedule_name,
           r.kind, a.name AS agent_name
    FROM runs r
    LEFT JOIN execution_events e ON e.tenant_id = r.tenant_id AND e.run_id = r.id AND e.event_key = 'end'
    LEFT JOIN workflows w ON w.tenant_id = r.tenant_id AND w.id = r.workflow_id
    LEFT JOIN workflow_schedules sch ON sch.tenant_id = r.tenant_id AND sch.id = r.schedule_id
    LEFT JOIN agents a ON a.tenant_id = r.tenant_id AND a.id = r.agent_id
    WHERE r.tenant_id = :t AND r.id = :i
    """
)
_UNSTARTED = text(
    """
    SELECT d.started_at, r.id AS run_id, r.tenant_id, r.agent_id, r.agent_version AS version, v.spec, r.input
    FROM run_subscription_deliveries d
    JOIN runs r ON r.tenant_id = d.tenant_id AND r.id = d.turn_run_id AND r.status = 'queued'
    JOIN agent_versions v ON v.tenant_id = r.tenant_id AND v.agent_id = r.agent_id AND v.version = r.agent_version
    WHERE d.state = 'started' AND d.started_at > :newer_than
      AND (CAST(:tenant AS text) IS NULL OR d.tenant_id = :tenant)
      AND (d.started_at, r.id) > (:after_at, :after_id)
    ORDER BY d.started_at, r.id
    LIMIT :limit
    """
)


class RunSubscriptionStore:
    """Tenant-scoped CRUD for the API, and the delivery steps for the worker (every tenant, by id)."""

    def __init__(self, engine: Any):
        self.engine = engine
        self.Session = sessionmaker(bind=engine)

    # ------------------------------------------------------------------------------- CRUD

    def create(
        self, tenant_id: str, *, conversation_id: str, agent_id: str, workflow_id: str, schedule_id: str | None,
        on: Sequence[str], enabled: bool, created_by: str, creator_kind: str, creator_subject: str,
        creator_key_id: str | None,
    ) -> dict[str, Any]:
        if not tenant_id:
            raise ValueError("tenant_id is required")
        if not on or set(on) - set(SUBSCRIPTION_STATUSES):
            raise ValueError(f"on takes {SUBSCRIPTION_STATUSES}")
        now = _now()
        row = RunSubscriptionModel(
            id=str(uuid.uuid4()), tenant_id=tenant_id, conversation_id=str(conversation_id), agent_id=str(agent_id),
            workflow_id=str(workflow_id), schedule_id=None if schedule_id is None else str(schedule_id),
            on_statuses=list(on), enabled=enabled, created_by=created_by, creator_kind=creator_kind,
            creator_subject=creator_subject, creator_key_id=creator_key_id, active_since=now, created_at=now,
            updated_at=now,
        )
        with self.Session() as session:
            session.add(row)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                raise SubscriptionExists() from None
            return _subscription(row)

    def _row(self, session, tenant_id: str, subscription_id: str, *, lock: bool = False) -> RunSubscriptionModel | None:
        statement = select(RunSubscriptionModel).where(
            RunSubscriptionModel.tenant_id == tenant_id, RunSubscriptionModel.id == str(subscription_id)
        )
        return session.scalars(statement.with_for_update() if lock else statement).first()

    def get(self, tenant_id: str, subscription_id: str) -> dict[str, Any] | None:
        with self.Session() as session:
            row = self._row(session, tenant_id, subscription_id)
            return None if row is None else _subscription(row)

    def list(
        self, tenant_id: str, *, conversation_id: str | None = None, agent_id: str | None = None,
        workflow_id: str | None = None, agent_ids: Sequence[str] | None = None,
        workflow_ids: Sequence[str] | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Newest first. `agent_ids` / `workflow_ids` limit the list to those (per-resource access); None: no limit."""
        model = RunSubscriptionModel
        statement = select(model).where(model.tenant_id == tenant_id, model.source_run_id.is_(None))
        for column, value in ((model.conversation_id, conversation_id), (model.agent_id, agent_id),
                              (model.workflow_id, workflow_id)):
            if value is not None:
                statement = statement.where(column == str(value))
        for column, ids in ((model.agent_id, agent_ids), (model.workflow_id, workflow_ids)):
            if ids is not None:
                statement = statement.where(column.in_([str(i) for i in ids]))
        statement = statement.order_by(model.created_at.desc(), model.id.desc()).limit(limit)
        with self.Session() as session:
            return [_subscription(row) for row in session.scalars(statement)]

    def update(
        self, tenant_id: str, subscription_id: str, *, on: Sequence[str] | None = None, enabled: bool | None = None,
        creator: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Change `on` or `enabled`. Enabling it, or changing `on`, delivers only runs that finish from now on;
        disabling it skips what is waiting. `creator` (as `create` takes it): who it delivers for from now on."""
        with self.Session() as session:
            row = self._row(session, tenant_id, subscription_id, lock=True)
            if row is None:
                return None
            now = _now()
            for name, value in (creator or {}).items():
                if name not in _CREATOR_FIELDS:
                    raise ValueError(f"unknown creator field {name}")
                setattr(row, name, value)
            if on is not None and list(on) != list(row.on_statuses):
                row.on_statuses = list(on)
                row.active_since = now
            if enabled is True:
                if not row.enabled:
                    row.active_since = now
                row.enabled, row.disabled_reason = True, None
            elif enabled is False and row.enabled:
                row.enabled = False
                self._skip_pending(session, row.tenant_id, str(row.id), "subscription_disabled")
            row.updated_at = now
            session.commit()
            return _subscription(row)

    def delete(self, tenant_id: str, subscription_id: str) -> bool:
        with self.Session() as session:
            row = self._row(session, tenant_id, subscription_id, lock=True)
            if row is None:
                return False
            self._skip_pending(session, tenant_id, str(row.id), "subscription_deleted")
            session.delete(row)
            session.commit()
            return True

    def deliveries(
        self, tenant_id: str, *, subscription_id: str | None = None, source_run_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """The ledger, newest source run first."""
        model = RunSubscriptionDeliveryModel
        statement = select(model).where(model.tenant_id == tenant_id)
        if subscription_id is not None:
            statement = statement.where(model.subscription_id == str(subscription_id))
        if source_run_id is not None:
            statement = statement.where(model.source_run_id == str(source_run_id))
        statement = statement.order_by(model.source_finished_at.desc(), model.source_run_id.desc()).limit(limit)
        with self.Session() as session:
            return [_delivery(row) for row in session.scalars(statement)]

    # ------------------------------------------------------------------------------- the ledger

    def _record(self, session, row: RunSubscriptionDeliveryModel) -> None:
        """A decision about a source run (started, or skipped with a reason): an event on the source run, after its
        `end`, and an audit row, in the caller's transaction."""
        started = row.state == STARTED
        append_event_in_session(
            session, row.tenant_id, row.source_run_id, f"subscription:{row.subscription_id}", "subscription_delivery",
            {"subscription_id": str(row.subscription_id), "conversation_id": row.conversation_id, "state": row.state,
             "turn_run_id": row.turn_run_id if started else None, "reason": None if started else row.reason},
        )
        audit_in_session(session, AuditEntry(
            tenant_id=row.tenant_id, actor_kind="service", actor_subject=str(row.subscription_id),
            action="run_subscription.deliver", outcome="success" if started else "denied",
            resource_kind=SUBSCRIPTION_RESOURCE, resource_id=str(row.subscription_id), run_id=row.source_run_id,
            detail={"reason": None if started else row.reason, "status": row.status},
        ))

    def _skip(self, session, row: RunSubscriptionDeliveryModel, reason: str) -> None:
        row.state, row.reason, row.updated_at = SKIPPED, reason, _now()
        self._record(session, row)

    def _skip_pending(self, session, tenant_id: str, subscription_id: str, reason: str) -> None:
        model = RunSubscriptionDeliveryModel
        rows = session.scalars(
            select(model)
            .where(model.tenant_id == tenant_id, model.subscription_id == subscription_id, model.state == PENDING)
            .order_by(model.source_finished_at, model.source_run_id)
            .with_for_update()
        ).all()
        for row in rows:
            self._skip(session, row, reason)

    def _ancestry(self, session, tenant_id: str, run_id: str) -> list[tuple[str, str, str | None]]:
        """The run and the runs that led to it: its parents, and the agent run that started it over the control
        plane. Each item: (run id, kind, conversation id)."""
        found: list[tuple[str, str, str | None]] = []
        seen: set[str] = set()
        current: str | None = run_id
        while current is not None and current not in seen and len(found) < MAX_ANCESTORS:
            seen.add(current)
            row = session.execute(_ANCESTOR, {"t": tenant_id, "i": current}).first()
            if row is None:
                break
            found.append((current, row.kind, row.conversation_id))
            current = row.parent_run_id
            if current is None and (row.principal or "").startswith(CONTROL_PLANE_PRINCIPAL):
                current = row.principal[len(CONTROL_PLANE_PRINCIPAL):]
        return found

    def _lineage(self, session, tenant_id: str, run_id: str, target: str, max_depth: int) -> tuple[int, list, str | None]:
        """(depth, chain, why not to deliver) of the turn this source run would start in conversation `target`."""
        ancestry = self._ancestry(session, tenant_id, run_id)
        ids = [item[0] for item in ancestry]
        model = RunSubscriptionDeliveryModel
        origins = {
            row.turn_run_id: row
            for row in session.scalars(
                select(model).where(model.tenant_id == tenant_id, model.state == STARTED, model.turn_run_id.in_(ids))
            )
        }
        origin = next((origins[i] for i in ids if i in origins), None)
        chain: list[str] = [] if origin is None else list(origin.chain)
        chain += [c for _, _, c in reversed(ancestry) if c is not None and c not in chain]
        depth = 1 if origin is None else origin.depth + 1
        reason = None
        if any(kind == "eval" for _, kind, _ in ancestry):
            reason = "eval_run"
        elif target in chain:
            reason = "loop"
        elif depth > max_depth:
            reason = "depth_exceeded"
        return depth, chain if target in chain else [*chain, target], reason

    def discover(self, *, horizon: timedelta, max_depth: int, limit: int, tenant_id: str | None = None) -> dict[str, int]:
        """Write the ledger rows of newly finished source runs, oldest first. Idempotent. `tenant_id` narrows the scan
        (tests); the worker reads every tenant."""
        counts = {"pending": 0, "skipped": 0}
        values = {"horizon": _now() - horizon, "tenant": tenant_id, "limit": limit}
        with self.Session() as session:
            candidates = [*session.execute(_CANDIDATES, values).all(), *session.execute(_CHILD_CANDIDATES, values).all()]
        for found in candidates:
            with self.Session() as session:
                subscription = self._row(session, found.tenant_id, found.subscription_id, lock=True)
                if subscription is None or not subscription.enabled:
                    continue
                depth, chain, reason = self._lineage(
                    session, found.tenant_id, found.run_id, found.conversation_id, max_depth
                )
                if subscription.source_run_id is not None:
                    # A conversation's own child: the loop and depth rules cannot apply (the child's ancestry IS the
                    # conversation); the hourly cap of the delivery bounds a supervisor that keeps starting children.
                    if found.parent_cancelled:
                        reason = "parent_cancelled"
                    elif reason != "eval_run":
                        reason = None
                now = _now()
                inserted = session.execute(
                    insert(RunSubscriptionDeliveryModel)
                    .values(
                        subscription_id=found.subscription_id, source_run_id=found.run_id, tenant_id=found.tenant_id,
                        conversation_id=found.conversation_id, status=found.status, state=PENDING,
                        turn_run_id=str(subscription_turn_run_id(found.subscription_id, found.run_id)),
                        depth=depth, chain=chain, source_finished_at=found.finished_at, created_at=now, updated_at=now,
                    )
                    .on_conflict_do_nothing()
                    .returning(RunSubscriptionDeliveryModel.source_run_id)
                ).first()
                if inserted is None:
                    continue
                if reason is None:
                    counts["pending"] += 1
                else:
                    row = session.get(RunSubscriptionDeliveryModel, (found.subscription_id, found.run_id))
                    self._skip(session, row, reason)
                    counts["skipped"] += 1
                session.commit()
        return counts

    def pending_subscriptions(self, limit: int, tenant_id: str | None = None) -> list[dict[str, Any]]:
        """The subscriptions with a delivery waiting, longest waiting first (as `get` returns them)."""
        model = RunSubscriptionDeliveryModel
        waiting = (
            select(model.subscription_id, func.min(model.updated_at).label("since"))
            .where(model.state == PENDING)
            .group_by(model.subscription_id)
            .subquery()
        )
        statement = (
            select(RunSubscriptionModel)
            .join(waiting, waiting.c.subscription_id == RunSubscriptionModel.id)
            .order_by(waiting.c.since, RunSubscriptionModel.id)
            .limit(limit)
        )
        if tenant_id is not None:
            statement = statement.where(RunSubscriptionModel.tenant_id == tenant_id)
        with self.Session() as session:
            return [_subscription(row) for row in session.scalars(statement)]

    def _target(self, session, subscription: RunSubscriptionModel) -> tuple[int | None, str | None]:
        """(the agent version to run, None) or (None, why the target can no longer be woken)."""
        keys = {"t": subscription.tenant_id, "a": subscription.agent_id, "c": subscription.conversation_id}
        # FOR SHARE until the commit: an archive (which locks the row) waits for this turn, or this sees it.
        agent = session.execute(
            text("SELECT archived FROM agents WHERE id = :a AND tenant_id = :t FOR SHARE"), keys
        ).first()
        if agent is None:
            return None, "agent_deleted"
        if agent.archived:
            return None, "agent_archived"
        conversation = session.execute(
            text("SELECT agent_id FROM conversations WHERE id = :c AND tenant_id = :t"), keys
        ).first()
        if conversation is None or conversation.agent_id != subscription.agent_id:
            return None, "conversation_deleted"
        version = session.execute(
            text("SELECT version, spec FROM agent_versions WHERE agent_id = :a AND tenant_id = :t"
                 " ORDER BY version DESC LIMIT 1"),
            keys,
        ).first()
        if version is None:
            return None, "agent_not_published"
        try:
            validate_request_context(AgentSpec.model_validate(version.spec).context_fields, None)
        except RequestContextError:
            return None, "agent_requires_request_context"
        except ValueError:
            return None, "agent_spec_invalid"
        return version.version, None

    def _disable(self, session, subscription: RunSubscriptionModel, reason: str) -> None:
        subscription.enabled, subscription.disabled_reason, subscription.updated_at = False, reason, _now()
        audit_in_session(session, AuditEntry(
            tenant_id=subscription.tenant_id, actor_kind="service", actor_subject=str(subscription.id),
            action="run_subscription.disable", outcome="failed", resource_kind=SUBSCRIPTION_RESOURCE,
            resource_id=str(subscription.id), detail={"reason": reason},
        ))
        self._skip_pending(session, subscription.tenant_id, str(subscription.id), reason)

    def defer(self, tenant_id: str, subscription_id: str, reason: str) -> None:
        """Nothing could be decided (the permission check had no answer): what waits stays pending, with the reason,
        and goes to the back of the queue."""
        model = RunSubscriptionDeliveryModel
        with self.Session() as session:
            session.execute(
                update(model)
                .where(model.tenant_id == tenant_id, model.subscription_id == str(subscription_id),
                       model.state == PENDING)
                .values(reason=reason, attempts=model.attempts + 1, updated_at=_now())
            )
            session.commit()

    def deliver_next(
        self, tenant_id: str, subscription_id: str, *, refusal: str | None, roles: Sequence[str] | None,
        checked_at: datetime | None, max_per_hour: int, pending_ttl: timedelta,
    ) -> str:
        """Decide the subscription's oldest waiting delivery. `refusal`, `roles` and `checked_at` are the answer of
        the permission check made just before: why it may no longer deliver (or None), the current roles of the person
        it delivers for (the turn acts with them) and the subscription's `updated_at` that was checked (None: not
        compared). Returns `started`, `skipped`, `busy` (the conversation's latest turn has not ended: it stays
        pending) or `none` (nothing to do, another worker holds the subscription, or it changed since the check)."""
        runs = RunStore(self.engine)
        model = RunSubscriptionDeliveryModel
        with self.Session() as session:
            subscription = session.scalars(
                select(RunSubscriptionModel)
                .where(RunSubscriptionModel.tenant_id == tenant_id, RunSubscriptionModel.id == str(subscription_id))
                .with_for_update(skip_locked=True)
            ).first()
            if subscription is None or (checked_at is not None and subscription.updated_at != checked_at):
                return "none"
            row = session.scalars(
                select(model)
                .where(model.tenant_id == tenant_id, model.subscription_id == str(subscription.id),
                       model.state == PENDING)
                .order_by(model.source_finished_at, model.source_run_id)
                .limit(1)
                .with_for_update()
            ).first()
            if row is None:
                return "none"
            row.attempts += 1
            if not subscription.enabled:
                self._skip(session, row, subscription.disabled_reason or "subscription_disabled")
                session.commit()
                return SKIPPED
            version, gone = self._target(session, subscription)
            if refusal is not None or gone is not None:
                self._disable(session, subscription, gone or refusal)  # type: ignore[arg-type]
                session.commit()
                return SKIPPED
            now = _now()
            if row.created_at <= now - pending_ttl:
                self._skip(session, row, "expired")
                session.commit()
                return SKIPPED
            counted = model.subscription_id == str(subscription.id)
            if subscription.source_run_id is not None:  # one conversation, all of its children together
                counted = model.subscription_id.in_(
                    select(RunSubscriptionModel.id).where(
                        RunSubscriptionModel.tenant_id == tenant_id,
                        RunSubscriptionModel.conversation_id == subscription.conversation_id,
                        RunSubscriptionModel.source_run_id.is_not(None),
                    )
                )
            recent = session.scalar(
                select(func.count()).select_from(model).where(
                    model.tenant_id == tenant_id, counted, model.state == STARTED,
                    model.started_at > now - timedelta(hours=1),
                )
            )
            if recent >= max_per_hour:
                self._skip(session, row, "rate_limited")
                session.commit()
                return SKIPPED
            source = session.execute(_SOURCE, {"t": tenant_id, "i": row.source_run_id}).first()
            if source is None:
                row.state, row.reason, row.updated_at = SKIPPED, "source_run_deleted", now
                session.commit()
                return SKIPPED
            person = subscription.creator_subject if subscription.creator_kind == "user" else None
            # The turn is created in this transaction only: a run that already has its derived id is not this delivery's.
            if session.get(RunModel, row.turn_run_id) is not None:
                self._skip(session, row, DERIVED_RUN_MISMATCH)
                session.commit()
                return SKIPPED
            try:
                child = subscription.source_run_id is not None
                _, created = runs.within(session).create_turn(
                    tenant_id, subscription.conversation_id, version, _turn_input(row.status, source, child=child),
                    uuid.UUID(row.turn_run_id),
                    actor=RunActor(
                        kind="service", subject=str(subscription.id), on_behalf_of=person,
                        roles=None if person is None else tuple(sorted(roles or ())),
                        key_id=subscription.creator_key_id,  # a key's subscription wakes the agent with the key's rights
                    ),
                )
            except TurnInProgress:
                row.reason, row.updated_at = "conversation_busy", now
                session.commit()
                return "busy"
            except ConversationNotFound:  # deleted since the check above
                self._disable(session, subscription, "conversation_deleted")
                session.commit()
                return SKIPPED
            if not created:  # taken since the check above: nothing is written, the next tick decides
                return "none"
            row.state, row.reason, row.started_at, row.updated_at = STARTED, None, now, now
            self._record(session, row)
            if child:
                self._notice_events(session, subscription, row, source)
            session.commit()
            return STARTED

    def _notice_events(self, session, subscription: RunSubscriptionModel, row: Any, source: Any) -> None:
        """A child's end is a message too: an event in both runs (the child's after its `end`, and the turn's)."""
        mid = notice_id(row.source_run_id)
        data = {"message_id": mid, "kind": "notice", "direction": "to_parent", "status": source.status}
        append_event_in_session(
            session, row.tenant_id, row.source_run_id, event_key(mid, "sent"), "agent_message_sent",
            {**data, "peer_run_id": row.turn_run_id},
        )
        append_event_in_session(
            session, row.tenant_id, row.turn_run_id, event_key(mid, "received"), "agent_message_received",
            {**data, "peer_run_id": row.source_run_id, "in_input": True},
        )

    def unstarted_turns(
        self, *, horizon: timedelta, tenant_id: str | None = None, limit: int = 200,
        after: tuple[datetime, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Turns a delivery created that are still `queued`, oldest first: what the orchestrator may not have been
        given yet (handing it one it has is a no-op). Each carries `started_at` and `run_id`, the next page's
        `after`."""
        after_at, after_id = after or (datetime(1970, 1, 1, tzinfo=timezone.utc), "")
        with self.Session() as session:
            rows = session.execute(
                _UNSTARTED,
                {"newer_than": _now() - horizon, "tenant": tenant_id, "limit": limit, "after_at": after_at,
                 "after_id": after_id},
            ).all()
        return [
            {"run_id": r.run_id, "tenant_id": r.tenant_id, "agent_id": r.agent_id, "version": r.version,
             "spec_json": json.dumps(r.spec), "input": r.input, "started_at": r.started_at}
            for r in rows
        ]


def _turn_input(status: str, source: Any, *, child: bool = False) -> str:
    """The input of the turn: the source run as data (eap_schemas.run_subscriptions). `child`: one the woken agent
    started in the background; its stored status (needs_attention too) is named."""
    if child:
        described: dict[str, Any] = {
            "kind": f"child_{source.kind}", "run_id": source.id,
            "name": (source.agent_name if source.kind == "agent" else source.workflow_name) or source.id,
            "run_status": source.status,
        }
    else:
        described = {
            "kind": "workflow" if source.schedule_id is None else "schedule", "workflow_id": source.workflow_id,
        }
        if source.schedule_id is not None:
            described["schedule_id"] = str(source.schedule_id)
        name = source.workflow_name or source.workflow_id
        if source.schedule_name:
            name = f"{name} / {source.schedule_name}"
        described |= {"run_id": source.id, "name": name}
    failed = status in ("failed", "cancelled")
    unknown = source.status == "needs_attention"
    return subscription_turn_input(
        source=described, status=status, output=None if failed else source.output,
        error_code=source.error_code if failed else None, error=source.error if failed else None,
        started_at=_iso(source.started_at), finished_at=_iso(source.finished_at),
        cost_usd=None if source.cost_usd is None else format(source.cost_usd.normalize(), "f"), child=child,
        unknown=unknown,
    )


__all__ = [
    "PENDING",
    "SKIPPED",
    "STARTED",
    "RunSubscriptionDeliveryModel",
    "RunSubscriptionModel",
    "RunSubscriptionStore",
    "SubscriptionExists",
]
