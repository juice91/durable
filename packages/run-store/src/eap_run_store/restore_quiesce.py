"""The quiesce of restored databases (0056_restore_quiesce). All SQL of it.

A restore brings back what was under way at the backup point. Those effects may have happened since, and nothing in the
databases knows, so nothing may go on by itself: unfinished runs end `needs_attention`, workflow schedules and run
subscriptions are paused, undelivered agent messages are dropped, running knowledge-base syncs and ingests are closed,
and the active row keeps the worker from starting and the API from taking changes until an operator releases it. Cancelling the
DBOS workflows is the caller's work (eap_worker.restore_quiesce); this records which.

Operator work across every tenant (`tenant_id` narrows it for tests); each row it changes is written with its tenant.
Every step records what it did in the same transaction, so a quiesce that is cut off is run again and loses nothing.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import DateTime, Identity, Integer, PrimaryKeyConstraint, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_run_store.agent_messages import QUEUED, AgentMessageModel, AgentMessageStore
from eap_run_store.approvals import close_open_for_tree_in_session
from eap_run_store.knowledge import KnowledgeStore
from eap_run_store.run_subscriptions import (
    PENDING,
    RunSubscriptionDeliveryModel,
    RunSubscriptionModel,
    RunSubscriptionStore,
)
from eap_run_store.schedules import WorkflowScheduleModel
from eap_run_store.store import (
    END_EVENT_KEY,
    TERMINAL_RUN_STATUSES,
    Base,
    RunModel,
    SideEffectModel,
    _end_event,
    _finish_from_end_in_session,
    _finish_values,
    append_event_in_session,
    lock_run_for_append,
    notify_run_in_session,
)

# What a paused schedule or subscription, a dropped message and a flagged run's end say.
REASON = "restore_quiesced"
RUN_ERROR = (
    "The platform was restored from a backup while this run was unfinished. It was not resumed: what it did after the "
    "backup point is unknown. Check its effects before you run it again."
)
_SECTIONS = (
    "workflows_cancelled", "runs_flagged", "schedules_paused", "subscriptions_paused", "messages_dropped",
    "syncs_closed",
)

_ACTIVE = text("SELECT id, entered_at, report FROM restore_quiesce WHERE released_at IS NULL")
_ACTIVE_FOR_UPDATE = text("SELECT id, entered_at, report FROM restore_quiesce WHERE released_at IS NULL FOR UPDATE")
# One quiesce at a time: two commands that begin together must find one row.
_BEGIN_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('eap.restore_quiesce'))")
_BEGIN = text("INSERT INTO restore_quiesce (report) VALUES (CAST(:report AS jsonb))")
_LOCK = text("SELECT report FROM restore_quiesce WHERE id = :i FOR UPDATE")
_WRITE = text("UPDATE restore_quiesce SET report = CAST(:report AS jsonb) WHERE id = :i")
_CLOSE_SYNCS = text(
    "UPDATE kb_source_syncs SET status = 'needs_attention', completed_at = now()"
    " WHERE status = 'running' AND (CAST(:tenant AS text) IS NULL OR tenant_id = :tenant)"
    " RETURNING tenant_id, source_id, run_id"
)


class RestoreQuiesceModel(Base):
    __tablename__ = "restore_quiesce"

    id: Mapped[int] = mapped_column("id", Integer, Identity(), nullable=False)
    entered_at: Mapped[datetime] = mapped_column(
        "entered_at", DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    released_at: Mapped[datetime | None] = mapped_column("released_at", DateTime(timezone=True), nullable=True)
    report: Mapped[dict] = mapped_column("report", JSONB, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("id", name="restore_quiesce_pkey"),)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class RestoreQuiesceStore:
    def __init__(self, engine: Any):
        self.engine = engine
        self.Session = sessionmaker(bind=engine)

    def active(self) -> dict[str, Any] | None:
        """`{id, entered_at, report}` of the quiesce nobody has released, or None."""
        with self.engine.connect() as conn:
            row = conn.execute(_ACTIVE).first()
        return None if row is None else {"id": row.id, "entered_at": row.entered_at, "report": row.report}

    def begin(self) -> int:
        """Make the platform quiesced (or keep it so); the id of the active quiesce."""
        with self.engine.begin() as conn:
            conn.execute(_BEGIN_LOCK)
            if conn.execute(_ACTIVE).first() is None:
                conn.execute(_BEGIN, {"report": json.dumps({section: [] for section in _SECTIONS})})
            return conn.execute(_ACTIVE).one().id

    def record_workflows(self, quiesce_id: int, workflows: Sequence[dict[str, Any]]) -> None:
        """The DBOS workflows about to be cancelled (`workflow_id` and what describes it), each once."""
        with self.Session() as session:
            self._record(session, quiesce_id, "workflows_cancelled", workflows, key="workflow_id")
            session.commit()

    def quiesce_data(self, quiesce_id: int, *, tenant_id: str | None = None) -> None:
        """Pause and end everything in the application database that would otherwise go on. Repeatable."""
        self._pause_schedules(quiesce_id, tenant_id)
        self._pause_subscriptions(quiesce_id, tenant_id)
        self._drop_messages(quiesce_id, tenant_id)
        self._flag_runs(quiesce_id, tenant_id)
        with self.Session() as session:
            rows = session.execute(_CLOSE_SYNCS, {"tenant": tenant_id}).mappings().all()
            self._record(session, quiesce_id, "syncs_closed", [dict(r) for r in rows], key="run_id")
            session.commit()

    def release(
        self, next_fire: Callable[[str, str, datetime], datetime], *, resume_schedules: bool = True
    ) -> dict[str, Any] | None:
        """End the quiesce, in one transaction. The subscriptions it paused deliver only what finishes from now on; the
        schedules it paused fire at their next time after now (`next_fire(cron, timezone, now)`), never for the window
        they missed, unless `resume_schedules` is False (they stay off, to be switched on one by one). What a person
        changed meanwhile is left as it is. None when nothing is quiesced."""
        with self.Session() as session:
            row = session.execute(_ACTIVE_FOR_UPDATE).first()
            if row is None:
                return None
            now = _now()
            resumed: list[str] = []
            for item in row.report["schedules_paused"] if resume_schedules else []:
                schedule = session.get(WorkflowScheduleModel, item["schedule_id"], with_for_update=True)
                if schedule is None or schedule.active or schedule.last_error != REASON:
                    continue
                schedule.active, schedule.last_error, schedule.updated_at = True, None, now
                schedule.next_fire_at = next_fire(schedule.cron, schedule.timezone, now)
                schedule.revision += 1
                resumed.append(item["schedule_id"])
            subscriptions: list[str] = []
            model = RunSubscriptionModel
            for item in row.report["subscriptions_paused"]:
                changed = session.execute(
                    update(model)
                    .where(model.tenant_id == item["tenant_id"], model.id == item["subscription_id"],
                           model.enabled.is_(False), model.disabled_reason == REASON)
                    .values(enabled=True, disabled_reason=None, active_since=now, updated_at=now)
                    .returning(model.id)
                ).first()
                if changed is not None:
                    subscriptions.append(item["subscription_id"])
            session.execute(
                text("UPDATE restore_quiesce SET released_at = :now WHERE id = :i"), {"now": now, "i": row.id}
            )
            session.commit()
        return {"id": row.id, "schedules_resumed": resumed, "subscriptions_resumed": subscriptions}

    # ------------------------------------------------------------------------------- the steps

    def _record(self, session, quiesce_id: int, section: str, items: Sequence[dict[str, Any]], *, key: str) -> None:
        if not items:
            return
        report = session.execute(_LOCK, {"i": quiesce_id}).scalar_one()
        known = {item[key] for item in report[section]}
        for item in items:
            if item[key] not in known:
                known.add(item[key])
                report[section].append({k: None if v is None else str(v) if k.endswith("_id") else v
                                        for k, v in item.items()})
        session.execute(_WRITE, {"i": quiesce_id, "report": json.dumps(report)})

    def _pause_schedules(self, quiesce_id: int, tenant_id: str | None) -> None:
        model = WorkflowScheduleModel
        statement = update(model).where(model.active.is_(True))
        if tenant_id is not None:
            statement = statement.where(model.tenant_id == tenant_id)
        with self.Session() as session:
            rows = session.execute(
                statement.values(active=False, last_error=REASON, revision=model.revision + 1, updated_at=_now())
                .returning(model.id, model.tenant_id, model.workflow_id, model.name)
                .execution_options(synchronize_session=False)
            ).all()
            self._record(session, quiesce_id, "schedules_paused", [
                {"schedule_id": r.id, "tenant_id": r.tenant_id, "workflow_id": r.workflow_id, "name": r.name}
                for r in rows
            ], key="schedule_id")
            session.commit()

    def _pause_subscriptions(self, quiesce_id: int, tenant_id: str | None) -> None:
        subscriptions = RunSubscriptionStore(self.engine)
        model, delivery = RunSubscriptionModel, RunSubscriptionDeliveryModel
        waiting = select(delivery.tenant_id, delivery.subscription_id).where(delivery.state == PENDING).distinct()
        statement = update(model).where(model.enabled.is_(True))
        if tenant_id is not None:
            statement = statement.where(model.tenant_id == tenant_id)
            waiting = waiting.where(delivery.tenant_id == tenant_id)
        with self.Session() as session:
            rows = session.execute(
                statement.values(enabled=False, disabled_reason=REASON, updated_at=_now())
                .returning(model.id, model.tenant_id)
                .execution_options(synchronize_session=False)
            ).all()
            self._record(session, quiesce_id, "subscriptions_paused", [
                {"subscription_id": r.id, "tenant_id": r.tenant_id} for r in rows
            ], key="subscription_id")
            for tenant, subscription_id in session.execute(waiting).all():
                subscriptions._skip_pending(session, tenant, str(subscription_id), REASON)
            session.commit()

    def _drop_messages(self, quiesce_id: int, tenant_id: str | None) -> None:
        messages = AgentMessageStore(self.engine)
        model = AgentMessageModel
        statement = select(model).where(model.state == QUEUED).order_by(model.seq).with_for_update()
        if tenant_id is not None:
            statement = statement.where(model.tenant_id == tenant_id)
        with self.Session() as session:
            rows = list(session.scalars(statement))
            for row in rows:
                messages._give_up(session, row.tenant_id, [row], REASON)
            self._record(session, quiesce_id, "messages_dropped", [
                {"message_id": r.id, "tenant_id": r.tenant_id, "sender_run_id": r.sender_run_id} for r in rows
            ], key="message_id")
            session.commit()

    def _flag_runs(self, quiesce_id: int, tenant_id: str | None) -> None:
        knowledge = KnowledgeStore(self.engine)
        statement = select(
            RunModel.tenant_id, RunModel.id, RunModel.kind, RunModel.knowledge_base_id, RunModel.input
        ).where(RunModel.status.not_in(TERMINAL_RUN_STATUSES))
        if tenant_id is not None:
            statement = statement.where(RunModel.tenant_id == tenant_id)
        with self.Session() as session:
            runs = session.execute(statement.order_by(RunModel.created_at, RunModel.id)).all()
        for tenant, run_id, kind, kb_id, run_input in runs:
            # Before the run's own write, so a quiesce cut off between the two does both again. The stranded-runs
            # sweep (eap_worker.stranded_runs) never looks at a finished run.
            if kind == "kb_ingest":
                knowledge.fail_unfinished_ingest(
                    tenant, str(kb_id), run_input, f"{REASON}: the ingest run ended without finishing"
                )
            with self.Session() as session:
                self._flag_run(session, quiesce_id, tenant, str(run_id))
                session.commit()

    def _flag_run(self, session, quiesce_id: int, tenant_id: str, run_id: str) -> None:
        current = lock_run_for_append(session, tenant_id, run_id)
        if current is None or current.status in TERMINAL_RUN_STATUSES:
            return
        end = _end_event(session, tenant_id, run_id)
        if end is not None:
            # It had ended; only the status was behind. Its own outcome stands.
            _finish_from_end_in_session(session, tenant_id, run_id, end)
        else:
            run = session.execute(
                select(RunModel.kind, RunModel.status).where(RunModel.id == run_id, RunModel.tenant_id == tenant_id)
            ).one()
            reserved = session.scalars(
                select(SideEffectModel.key)
                .where(SideEffectModel.tenant_id == tenant_id,
                       SideEffectModel.key.startswith(f"{run_id}:", autoescape=True),
                       SideEffectModel.state == "reserved")
                .order_by(SideEffectModel.key)
            ).all()
            status = "needs_attention"
            append_event_in_session(
                session, tenant_id, run_id, END_EVENT_KEY, "run_failed",
                {"status": status, "error": RUN_ERROR, "error_code": REASON},
            )
            session.execute(
                update(RunModel)
                .where(RunModel.id == run_id, RunModel.tenant_id == tenant_id)
                .values(status=status, error=RUN_ERROR, updated_at=_now(), **_finish_values(tenant_id, run_id, status))
                .execution_options(synchronize_session=False)
            )
            notify_run_in_session(session, tenant_id, run_id)
            self._record(session, quiesce_id, "runs_flagged", [{
                "run_id": run_id, "tenant_id": tenant_id, "kind": run.kind, "previous_status": run.status,
                "reserved_side_effects": list(reserved),
            }], key="run_id")
        close_open_for_tree_in_session(
            session, tenant_id=tenant_id, root_run_id=run_id, run_ids=[run_id], decided_at=_now()
        )
