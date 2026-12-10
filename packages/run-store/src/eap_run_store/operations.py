"""Proposals of operation cards (0070_operation_proposals): the table and `OperationProposalStore`. All SQL of them.

A Bot proposes a change; the platform writes a card for it (`eap_schemas.operations`) and keeps the proposal here, keyed
by the run and the tool call that raised it. The card never changes after it was shown: `record` keeps the first row.

    open        the card waits for a decision (an open row past `expires_at` counts as expired everywhere)
    claimed     an approver's decision was recorded and its change is being made (`claim`, in the decision's
                transaction: one claim wins, so a second approval changes nothing)
    succeeded / failed
                `finish`, once, from `claimed`; the code and a platform message, ids, never an object or a value
    unknown     a claim whose result never came before its lease ended: the platform does not run it again, and the
                run is told to look at the current state (`read_result` makes the change once, by a guarded update)
    stale       closed because what the card showed no longer holds
    denied      a person denied it (or the approval timed out)
    refused     the proposal could not be made into a card (code and message), recorded as it was answered

No foreign key: a run may belong to another branch. Every method takes the tenant and filters by it; `now` is a
parameter so a test controls the clock."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import CheckConstraint, DateTime, Index, PrimaryKeyConstraint, SmallInteger, String, Text, UniqueConstraint
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Mapped, Session, mapped_column

from eap_run_store.store import Base
from eap_schemas.operations import LEASE_SECONDS, OperationResult, ProposalStatus

STATUS_CHECK = "status IN ('open', 'claimed', 'succeeded', 'failed', 'unknown', 'stale', 'denied', 'refused')"

OUTCOME_UNKNOWN_MESSAGE = (
    "The platform could not confirm whether the change was made. Look at the current state before proposing it again."
)
AWAITING_MESSAGE = "The card is waiting for a person's decision."
EXPIRED_MESSAGE = "No one approved this card in time; nothing was changed."
DENIED_MESSAGE = "A person denied this card; nothing was changed."
STALE_MESSAGE = "What the card showed changed before it was approved; nothing was changed. Propose it again if it is still wanted."
NOT_FOUND_MESSAGE = "There is no proposal for this call."

_COLUMNS = (
    "tenant_id, id, run_id, tool_call_id, conversation_id, agent_id, acts_for, operation, args, args_hash,"
    " subject_hash, card, card_hash, summary, tier, status, code, message, ids, approver, lease_until, created_at,"
    " expires_at, claimed_at, finished_at"
)

_INSERT = text(
    "INSERT INTO operation_proposals (tenant_id, id, run_id, tool_call_id, conversation_id, agent_id, acts_for,"
    " operation, args, args_hash, subject_hash, card, card_hash, summary, tier, status, code, message, created_at,"
    " expires_at, finished_at) VALUES (:tenant_id, :id, :run_id, :tool_call_id, :conversation_id, :agent_id,"
    " :acts_for, :operation, :args, :args_hash, :subject_hash, :card, :card_hash, :summary, :tier, :status, :code,"
    " :message, :created_at, :expires_at, :finished_at)"
    " ON CONFLICT (tenant_id, run_id, tool_call_id) DO NOTHING"
).bindparams(bindparam("args", type_=JSONB), bindparam("card", type_=JSONB))
_GET = text(
    f"SELECT {_COLUMNS} FROM operation_proposals WHERE tenant_id = :tenant_id AND run_id = :run_id"
    " AND tool_call_id = :tool_call_id"
)
_GET_MANY = text(
    f"SELECT {_COLUMNS} FROM operation_proposals WHERE tenant_id = :tenant_id"
    " AND (run_id, tool_call_id) IN :keys"
).bindparams(bindparam("keys", expanding=True))
_OPEN_IN_CONVERSATION = text(
    "SELECT count(*) FROM operation_proposals WHERE tenant_id = :tenant_id AND conversation_id = :conversation_id"
    " AND status = 'open' AND expires_at > :now"
)
_IN_RUN = text("SELECT count(*) FROM operation_proposals WHERE tenant_id = :tenant_id AND run_id = :run_id")
_DENIED_BEFORE = text(
    "SELECT 1 FROM operation_proposals WHERE tenant_id = :tenant_id AND conversation_id = :conversation_id"
    " AND operation = :operation AND args_hash = :args_hash AND status = 'denied' LIMIT 1"
)
_CLAIM = text(
    "UPDATE operation_proposals SET status = 'claimed', approver = :approver, claimed_at = :now,"
    " lease_until = :lease_until WHERE tenant_id = :tenant_id AND run_id = :run_id AND tool_call_id = :tool_call_id"
    " AND status = 'open' AND expires_at > :now"
)
_CLOSE = text(
    "UPDATE operation_proposals SET status = :status, message = :message, finished_at = :now"
    " WHERE tenant_id = :tenant_id AND run_id = :run_id AND tool_call_id = :tool_call_id AND status = 'open'"
)
_FINISH = text(
    "UPDATE operation_proposals SET status = :status, code = :code, message = :message, ids = :ids,"
    " finished_at = :now WHERE tenant_id = :tenant_id AND run_id = :run_id AND tool_call_id = :tool_call_id"
    " AND status = 'claimed'"
).bindparams(bindparam("ids", type_=JSONB))
_LEASE_ENDED = text(
    "UPDATE operation_proposals SET status = 'unknown', code = 'outcome_unknown', message = :message,"
    " finished_at = :now WHERE tenant_id = :tenant_id AND run_id = :run_id AND tool_call_id = :tool_call_id"
    " AND status = 'claimed' AND lease_until <= :now"
)


class OperationProposalModel(Base):
    __tablename__ = "operation_proposals"

    tenant_id: Mapped[str] = mapped_column("tenant_id", String, nullable=False)
    id: Mapped[str] = mapped_column("id", PG_UUID(as_uuid=False), nullable=False)
    run_id: Mapped[str] = mapped_column("run_id", String, nullable=False)
    tool_call_id: Mapped[str] = mapped_column("tool_call_id", String, nullable=False)
    conversation_id: Mapped[str | None] = mapped_column("conversation_id", String, nullable=True)
    agent_id: Mapped[str] = mapped_column("agent_id", String, nullable=False)
    acts_for: Mapped[str] = mapped_column("acts_for", String, nullable=False)
    operation: Mapped[str] = mapped_column("operation", String, nullable=False)
    args: Mapped[dict] = mapped_column("args", JSONB, nullable=False)
    args_hash: Mapped[str] = mapped_column("args_hash", String, nullable=False)
    subject_hash: Mapped[str | None] = mapped_column("subject_hash", String, nullable=True)
    card: Mapped[dict | None] = mapped_column("card", JSONB, nullable=True)
    card_hash: Mapped[str | None] = mapped_column("card_hash", String, nullable=True)
    summary: Mapped[str | None] = mapped_column("summary", Text, nullable=True)
    tier: Mapped[int] = mapped_column("tier", SmallInteger, nullable=False)
    status: Mapped[str] = mapped_column("status", String, nullable=False)
    code: Mapped[str | None] = mapped_column("code", String, nullable=True)
    message: Mapped[str | None] = mapped_column("message", Text, nullable=True)
    ids: Mapped[dict | None] = mapped_column("ids", JSONB, nullable=True)
    approver: Mapped[str | None] = mapped_column("approver", String, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column("lease_until", DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column("expires_at", DateTime(timezone=True), nullable=False)
    claimed_at: Mapped[datetime | None] = mapped_column("claimed_at", DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column("finished_at", DateTime(timezone=True), nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "id", name="operation_proposals_pkey"),
        UniqueConstraint("tenant_id", "run_id", "tool_call_id", name="uq_operation_proposals_call"),
        CheckConstraint(STATUS_CHECK, name="ck_operation_proposals_status"),
        CheckConstraint("tier IN (1, 2, 3)", name="ck_operation_proposals_tier"),
        Index("ix_operation_proposals_conversation", "tenant_id", "conversation_id", "status"),
        Index("ix_operation_proposals_run", "tenant_id", "run_id"),
    )


@dataclass(frozen=True)
class NewProposal:
    """What `assess` records: an `open` proposal with its card, or a `refused` one with its code and message."""

    tenant_id: str
    run_id: str
    tool_call_id: str
    conversation_id: str | None
    agent_id: str
    acts_for: str
    operation: str
    args: dict[str, Any]
    args_hash: str
    subject_hash: str | None
    card: dict[str, Any] | None
    card_hash: str | None
    summary: str | None
    tier: int
    status: Literal["open", "refused"]
    code: str | None
    message: str | None
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class Proposal:
    tenant_id: str
    id: str
    run_id: str
    tool_call_id: str
    conversation_id: str | None
    agent_id: str
    acts_for: str
    operation: str
    args: dict[str, Any]
    args_hash: str
    subject_hash: str | None
    card: dict[str, Any] | None
    card_hash: str | None
    summary: str | None
    tier: int
    status: ProposalStatus
    code: str | None
    message: str | None
    ids: dict[str, Any] | None
    approver: str | None
    lease_until: datetime | None
    created_at: datetime
    expires_at: datetime
    claimed_at: datetime | None
    finished_at: datetime | None


@dataclass(frozen=True)
class OpenCounts:
    open_in_conversation: int
    in_run: int


def _proposal(row) -> Proposal:
    values = {name: getattr(row, name) for name in Proposal.__dataclass_fields__}
    values["id"] = str(values["id"])
    return Proposal(**values)


class OperationProposalStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def record(self, p: NewProposal) -> Proposal:
        """Store the proposal and return the stored row. The first row for (tenant, run, tool call) is kept: what a
        card showed never changes, and a repeated `assess` of the same call returns the card it first made."""
        with self.engine.begin() as conn:
            conn.execute(_INSERT, {
                "tenant_id": p.tenant_id, "id": str(uuid.uuid4()), "run_id": p.run_id, "tool_call_id": p.tool_call_id,
                "conversation_id": p.conversation_id, "agent_id": p.agent_id, "acts_for": p.acts_for,
                "operation": p.operation, "args": p.args, "args_hash": p.args_hash, "subject_hash": p.subject_hash,
                "card": p.card, "card_hash": p.card_hash, "summary": p.summary, "tier": p.tier, "status": p.status,
                "code": p.code, "message": p.message, "created_at": p.created_at, "expires_at": p.expires_at,
                "finished_at": p.created_at if p.status == "refused" else None,
            })
            row = conn.execute(_GET, {
                "tenant_id": p.tenant_id, "run_id": p.run_id, "tool_call_id": p.tool_call_id,
            }).one()
        return _proposal(row)

    def get(self, tenant_id: str, run_id: str, tool_call_id: str) -> Proposal | None:
        with self.engine.connect() as conn:
            row = conn.execute(_GET, {"tenant_id": tenant_id, "run_id": run_id, "tool_call_id": tool_call_id}).first()
        return _proposal(row) if row is not None else None

    def get_many(self, tenant_id: str, keys: Sequence[tuple[str, str]]) -> dict[tuple[str, str], Proposal]:
        """The proposals of these (run id, tool call id) pairs, for the inbox."""
        if not keys:
            return {}
        with self.engine.connect() as conn:
            rows = conn.execute(_GET_MANY, {"tenant_id": tenant_id, "keys": [tuple(k) for k in keys]}).all()
        return {(row.run_id, row.tool_call_id): _proposal(row) for row in rows}

    def open_counts(self, tenant_id: str, run_id: str, conversation_id: str | None, now: datetime) -> OpenCounts:
        """Open proposals of the conversation (an expired one is not open) and every proposal of the run."""
        with self.engine.connect() as conn:
            in_conversation = 0
            if conversation_id is not None:
                in_conversation = conn.execute(_OPEN_IN_CONVERSATION, {
                    "tenant_id": tenant_id, "conversation_id": conversation_id, "now": now,
                }).scalar_one()
            in_run = conn.execute(_IN_RUN, {"tenant_id": tenant_id, "run_id": run_id}).scalar_one()
        return OpenCounts(open_in_conversation=in_conversation, in_run=in_run)

    def denied_before(self, tenant_id: str, conversation_id: str | None, operation: str, args_hash: str) -> bool:
        """A person denied this operation with these arguments in this conversation."""
        if conversation_id is None:
            return False
        with self.engine.connect() as conn:
            return conn.execute(_DENIED_BEFORE, {
                "tenant_id": tenant_id, "conversation_id": conversation_id, "operation": operation,
                "args_hash": args_hash,
            }).first() is not None

    def claim(
        self, session: Session, tenant_id: str, run_id: str, tool_call_id: str, approver: str, now: datetime,
        lease_seconds: int = LEASE_SECONDS,
    ) -> bool:
        """In the decision's transaction: take the proposal from `open` to `claimed`. Exactly one caller gets True;
        an expired, decided or other tenant's proposal gets False."""
        result = session.execute(_CLAIM, {
            "tenant_id": tenant_id, "run_id": run_id, "tool_call_id": tool_call_id, "approver": approver,
            "now": now, "lease_until": now + timedelta(seconds=lease_seconds),
        })
        return result.rowcount == 1

    def close(
        self, session: Session, tenant_id: str, run_id: str, tool_call_id: str,
        status: Literal["denied", "stale"], message: str, now: datetime,
    ) -> None:
        """In the decision's transaction: close an `open` proposal as denied or stale. Anything else is left as it is."""
        session.execute(_CLOSE, {
            "tenant_id": tenant_id, "run_id": run_id, "tool_call_id": tool_call_id, "status": status,
            "message": message, "now": now,
        })

    def finish(
        self, tenant_id: str, run_id: str, tool_call_id: str, status: Literal["succeeded", "failed"],
        code: str | None, message: str | None, ids: dict[str, Any] | None, now: datetime,
    ) -> bool:
        """Record the result of a claimed proposal, once. False when it was not claimed (or a reader already
        found its lease ended and made it `unknown`, which then stays so)."""
        with self.engine.begin() as conn:
            result = conn.execute(_FINISH, {
                "tenant_id": tenant_id, "run_id": run_id, "tool_call_id": tool_call_id, "status": status,
                "code": code, "message": message, "ids": ids or {}, "now": now,
            })
        return result.rowcount == 1

    def read_result(self, tenant_id: str, run_id: str, tool_call_id: str, now: datetime) -> OperationResult:
        """What the run reads. A claimed proposal past its lease becomes `unknown`, once, and is never run again."""
        key = {"tenant_id": tenant_id, "run_id": run_id, "tool_call_id": tool_call_id}
        with self.engine.begin() as conn:
            conn.execute(_LEASE_ENDED, {**key, "message": OUTCOME_UNKNOWN_MESSAGE, "now": now})
            row = conn.execute(_GET, key).first()
        if row is None:
            return OperationResult(status="refused", code="not_found", message=NOT_FOUND_MESSAGE)
        status = row.status
        if status == "open":
            if row.expires_at <= now:
                return OperationResult(status="refused", code="expired", message=EXPIRED_MESSAGE)
            return OperationResult(status="pending", code="awaiting_approval", message=AWAITING_MESSAGE)
        if status == "claimed":
            return OperationResult(status="pending", code="in_progress", message="The change is being made.")
        if status == "unknown":
            return OperationResult(status="outcome_unknown", code="outcome_unknown", message=OUTCOME_UNKNOWN_MESSAGE)
        if status == "denied":
            return OperationResult(status="refused", code="denied", message=row.message or DENIED_MESSAGE)
        if status == "stale":
            return OperationResult(status="refused", code="changed_since_card", message=row.message or STALE_MESSAGE)
        if status == "refused":
            return OperationResult(status="refused", code=row.code, message=row.message)
        return OperationResult(status=status, code=row.code, message=row.message, ids=row.ids or {})


__all__ = ["NewProposal", "OpenCounts", "OperationProposalModel", "OperationProposalStore", "Proposal"]
