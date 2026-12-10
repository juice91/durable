"""Agents that manage workflows (0051): the run such an agent acts in, the workflows it manages and what a person was
asked to approve. All SQL of both tables lives here; every query filters by tenant."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Boolean, DateTime, Integer, PrimaryKeyConstraint, String, Text, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_run_store.store import TERMINAL_RUN_STATUSES, Base, starting_key
from eap_schemas.operations import OPERATIONS_TOOL_ID
from eap_schemas.supervision import WORKFLOW_MANAGEMENT_TOOL_ID

# A run's chain of parents is short (delegation depth is bounded); this only stops a corrupt cycle.
_MAX_PARENTS = 32


class AgentWorkflowModel(Base):
    __tablename__ = "agent_workflows"
    __table_args__ = (PrimaryKeyConstraint("tenant_id", "agent_id", "workflow_id", name="agent_workflows_pkey"),)

    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    agent_id: Mapped[str] = mapped_column(String, nullable=False)
    workflow_id: Mapped[str] = mapped_column(String, nullable=False)
    created: Mapped[bool] = mapped_column(Boolean, nullable=False)
    draft_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    approved_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"), default=lambda: datetime.now(timezone.utc)
    )


class AgentActionAssessmentModel(Base):
    __tablename__ = "agent_action_assessments"
    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "run_id", "tool_call_id", name="agent_action_assessments_pkey"),
    )

    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    run_id: Mapped[str] = mapped_column(String, nullable=False)
    tool_call_id: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    args_hash: Mapped[str] = mapped_column(String, nullable=False)
    subject_hash: Mapped[str] = mapped_column(String, nullable=False)
    needs_approval: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reasons: Mapped[list] = mapped_column(JSONB, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()"), default=lambda: datetime.now(timezone.utc)
    )


@dataclass(frozen=True)
class RootActor:
    """The run at the top of a run's chain of parents, and who started it."""

    run_id: str
    run_kind: str
    started_by_kind: str | None
    principal: str | None
    on_behalf_of: str | None
    roles: tuple[str, ...] | None


@dataclass(frozen=True)
class ManagingRun:
    """A live agent run and the spec it runs (a published version, or a draft test run's snapshot)."""

    run_id: str
    agent_id: str
    spec: dict[str, Any]
    is_draft: bool
    root: RootActor
    # The API key that started the run or the one at the top of its chain (`runs.started_by_key`); None: no key. Such a
    # run acts with that key's rights.
    key_id: str | None = None
    # The conversation the run belongs to (None: it has none, e.g. a child run).
    conversation_id: str | None = None

    @property
    def manages_workflows(self) -> bool:
        """Whether the spec has the workflow management capability."""
        return WORKFLOW_MANAGEMENT_TOOL_ID in (self.spec.get("tools") or ())

    @property
    def proposes_operations(self) -> bool:
        """Whether the spec has the `operations.propose` capability (operation cards)."""
        return OPERATIONS_TOOL_ID in (self.spec.get("tools") or ())


@dataclass(frozen=True)
class ManagedWorkflow:
    created: bool
    draft_hash: str | None
    approved_version: int | None


@dataclass(frozen=True)
class Assessment:
    action: str
    args_hash: str
    subject_hash: str
    needs_approval: bool
    reasons: tuple[str, ...]
    summary: str


_RUN = text(
    "SELECT r.id, r.kind, r.status, r.agent_id, r.parent_run_id, r.draft_spec, v.spec AS version_spec,"
    " r.started_by_kind, r.principal, r.on_behalf_of, r.actor_roles, r.started_by_key, r.conversation_id"
    " FROM runs r LEFT JOIN agent_versions v"
    " ON v.agent_id = r.agent_id AND v.tenant_id = r.tenant_id AND v.version = r.agent_version"
    " WHERE r.id = :r AND r.tenant_id = :t"
)


class AgentSupervisionStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.Session = sessionmaker(bind=engine)

    def managing_run(self, tenant_id: str, run_id: str) -> ManagingRun | None:
        """The tenant's live agent run `run_id` with its spec and root actor; None for any other run (unknown, another
        tenant's, ended, not an agent run)."""
        with self.engine.connect() as conn:
            run = conn.execute(_RUN, {"r": str(run_id), "t": tenant_id}).mappings().first()
            if run is None or run["kind"] != "agent" or run["status"] in TERMINAL_RUN_STATUSES:
                return None
            draft = run["version_spec"] is None
            spec = run["draft_spec"] if draft else run["version_spec"]
            if not isinstance(spec, dict):
                return None
            root = run
            for _ in range(_MAX_PARENTS):
                if root["parent_run_id"] is None:
                    break
                parent = conn.execute(_RUN, {"r": str(root["parent_run_id"]), "t": tenant_id}).mappings().first()
                if parent is None:
                    return None
                root = parent
            else:
                return None
        roles = root["actor_roles"]
        keys = (starting_key(r["started_by_key"], r["started_by_kind"], r["principal"]) for r in (run, root))
        key_id = next((k for k in keys if k is not None), None)
        return ManagingRun(
            str(run["id"]), str(run["agent_id"]), spec, draft,
            RootActor(
                str(root["id"]), root["kind"], root["started_by_kind"], root["principal"], root["on_behalf_of"],
                None if roles is None else tuple(roles),
            ),
            key_id,
            None if run["conversation_id"] is None else str(run["conversation_id"]),
        )

    # -- the workflows an agent manages ---------------------------------------------------------------------------

    def managed(self, tenant_id: str, agent_id: str, workflow_id: str) -> ManagedWorkflow | None:
        with self.Session() as session:
            row = session.get(AgentWorkflowModel, (tenant_id, str(agent_id), str(workflow_id)))
            return None if row is None else ManagedWorkflow(row.created, row.draft_hash, row.approved_version)

    def created_by(self, tenant_id: str, agent_id: str) -> set[str]:
        """The ids of the workflows the agent created."""
        with self.Session() as session:
            return set(session.scalars(
                select(AgentWorkflowModel.workflow_id).where(
                    AgentWorkflowModel.tenant_id == tenant_id, AgentWorkflowModel.agent_id == str(agent_id),
                    AgentWorkflowModel.created.is_(True),
                )
            ))

    def saved_draft(self, tenant_id: str, agent_id: str, workflow_id: str, draft_hash: str, *, created: bool = False) -> None:
        """Record the draft the agent saved (`created`: it made the workflow; never taken back by a later save)."""
        now = datetime.now(timezone.utc)
        statement = pg_insert(AgentWorkflowModel).values(
            tenant_id=tenant_id, agent_id=str(agent_id), workflow_id=str(workflow_id), created=created,
            draft_hash=draft_hash, updated_at=now,
        )
        statement = statement.on_conflict_do_update(
            constraint="agent_workflows_pkey", set_={"draft_hash": draft_hash, "updated_at": now}
        )
        with self.Session() as session, session.begin():
            session.execute(statement)

    def approved_publish(self, tenant_id: str, agent_id: str, workflow_id: str, version: int) -> None:
        """Record the first version the agent published with a person's approval (a later one changes nothing)."""
        with self.Session() as session, session.begin():
            session.execute(
                text(
                    "UPDATE agent_workflows SET approved_version = :v, updated_at = now() WHERE tenant_id = :t"
                    " AND agent_id = :a AND workflow_id = :w AND approved_version IS NULL"
                ),
                {"v": version, "t": tenant_id, "a": str(agent_id), "w": str(workflow_id)},
            )

    def require_new_approval(self, tenant_id: str, agent_id: str, workflow_id: str) -> None:
        """Forget that a person approved the agent's publish of the workflow: its next publish asks again."""
        with self.Session() as session, session.begin():
            session.execute(
                text(
                    "UPDATE agent_workflows SET approved_version = NULL, updated_at = now() WHERE tenant_id = :t"
                    " AND agent_id = :a AND workflow_id = :w"
                ),
                {"t": tenant_id, "a": str(agent_id), "w": str(workflow_id)},
            )

    # -- assessments ----------------------------------------------------------------------------------------------

    def record_assessment(self, tenant_id: str, run_id: str, tool_call_id: str, assessment: Assessment) -> Assessment:
        """Keep the first assessment of a tool call and return the kept one: what a card showed never changes."""
        statement = pg_insert(AgentActionAssessmentModel).values(
            tenant_id=tenant_id, run_id=str(run_id), tool_call_id=tool_call_id, action=assessment.action,
            args_hash=assessment.args_hash, subject_hash=assessment.subject_hash,
            needs_approval=assessment.needs_approval, reasons=list(assessment.reasons), summary=assessment.summary,
            created_at=datetime.now(timezone.utc),
        ).on_conflict_do_nothing(constraint="agent_action_assessments_pkey")
        with self.Session() as session, session.begin():
            session.execute(statement)
        kept = self.assessment(tenant_id, run_id, tool_call_id)
        assert kept is not None
        return kept

    def void_assessment(self, tenant_id: str, run_id: str, tool_call_id: str) -> None:
        """What the card showed is not what its approval was checked against: no content matches it any more, so the
        approved call is refused as changed since the approval."""
        with self.Session() as session, session.begin():
            row = session.get(AgentActionAssessmentModel, (tenant_id, str(run_id), tool_call_id))
            if row is not None:
                row.subject_hash = "void"

    def assessment(self, tenant_id: str, run_id: str, tool_call_id: str) -> Assessment | None:
        with self.Session() as session:
            row = session.get(AgentActionAssessmentModel, (tenant_id, str(run_id), tool_call_id))
            if row is None:
                return None
            return Assessment(
                row.action, row.args_hash, row.subject_hash, row.needs_approval, tuple(row.reasons), row.summary
            )
