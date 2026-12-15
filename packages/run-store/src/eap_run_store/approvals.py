"""The approvals projection (0014_approvals): every human decision a run waits for, in one inbox.

`pending_approvals` holds one row per tool approval (an agent run's gated tool call, kind `tool`)
or workflow approval step (kind `step`). The event log stays the source of truth: the row is written
in the transaction of the waiting event and updated in the transaction of the decision event, by
EventLog.append_approval_waiting, EventLog.append_tool_decision and EventLog.append_step_decision
(through `insert_waiting_in_session` and `record_decision_in_session` here), so the inbox never
disagrees with the events.

ApprovalStore reads the inbox, tenant-scoped, with keyset cursor pagination.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Sequence
from typing import Any, Literal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    PrimaryKeyConstraint,
    String,
    Text,
    and_,
    exists,
    func,
    literal,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.orm import Mapped, aliased, mapped_column, sessionmaker

from eap_run_store.cursor import InvalidRunCursor, MAX_CURSOR_LENGTH
from eap_run_store.store import TERMINAL_RUN_STATUSES, Base, ExecutionEventModel, RunModel

ApprovalKind = Literal["tool", "step"]
ApprovalStatus = Literal["pending", "decided"]
ApprovalDecision = Literal["approved", "denied", "timed_out"]

APPROVAL_KINDS = ("tool", "step")
APPROVAL_DECISIONS = ("approved", "denied", "timed_out")
# The projection's copy of a tool call's arguments: at most this many bytes of canonical JSON,
# else {"truncated": true} (the waiting event keeps the full arguments).
APPROVAL_ARGS_MAX_BYTES = 8 * 1024
TRUNCATED_ARGS: dict[str, Any] = {"truncated": True}

# The decision event type -> the projection's decision.
DECISION_BY_EVENT_TYPE: dict[str, str] = {
    "tool_approved": "approved",
    "tool_denied": "denied",
    "tool_approval_timed_out": "timed_out",
    "step_approved": "approved",
    "step_rejected": "denied",
    "step_timed_out": "timed_out",
}
TOOL_DECISION_TYPES = ("tool_approved", "tool_denied", "tool_approval_timed_out")
STEP_DECISION_TYPES = ("step_approved", "step_rejected", "step_timed_out")

# Same texts as migration 0014_approvals.
PA_KIND_CHECK = "kind IN ('tool', 'step')"
PA_TOOL_NAME_CHECK = "(kind = 'tool' AND tool_name IS NOT NULL) OR (kind = 'step' AND tool_name IS NULL)"
PA_DECISION_CHECK = "decision IS NULL OR decision IN ('approved', 'denied', 'timed_out')"
PA_DECIDED_CHECK = "(decided_at IS NULL) = (decision IS NULL)"


# The most levels of parent runs walked up from a run (RunStore's tree queries use the same bound).
MAX_RUN_NESTING = 16


def waiting_event_key(kind: ApprovalKind, approval_key: str) -> str:
    """The waiting event's key: `tool:{tool_call_id}:approval:waiting` or `step:{step_id}:waiting`."""
    return f"tool:{approval_key}:approval:waiting" if kind == "tool" else f"step:{approval_key}:waiting"


def decision_event_key(kind: ApprovalKind, approval_key: str) -> str:
    """The decision event's key: `tool:{tool_call_id}:approval:decision` or `step:{step_id}:decision`."""
    return f"tool:{approval_key}:approval:decision" if kind == "tool" else f"step:{approval_key}:decision"


def reminder_event_key(step_id: str) -> str:
    """The one reminder of a waiting step: `step:{step_id}:reminder`."""
    return f"step:{step_id}:reminder"


# What an inbox item of a workflow step adds from its waiting event's data (absent: None).
_WAIT_FACTS = ("on_timeout", "timeout_next", "deadline_reason")


def _event_columns() -> list[Any]:
    """Correlated reads beside a `pending_approvals` row: the reminder's time and the waiting event's facts. Both
    go through the events' (run_id, event_key) index; a tool approval has neither."""
    pa = PendingApprovalModel

    def read(column: Any, key: Any, label: str) -> Any:
        event = aliased(ExecutionEventModel, name=f"approval_{label}")
        return (
            select(column(event))
            .where(
                pa.kind == "step",
                event.tenant_id == pa.tenant_id,
                event.run_id == pa.run_id,
                event.event_key == key,
            )
            .correlate(pa)
            .scalar_subquery()
            .label(label)
        )

    waiting = func.concat("step:", pa.approval_key, ":waiting")
    return [
        read(lambda e: e.ts, func.concat("step:", pa.approval_key, ":reminder"), "reminded_at"),
        *(read(lambda e, name=name: e.data[name].astext, waiting, name) for name in _WAIT_FACTS),
    ]


def tool_approval_topic(run_id: str) -> str:
    """The DBOS message topic an agent run's gated tool calls wait on: `tool_approval:{run_id}`.
    One topic per run (all the gated calls of one model response wait in one loop). Shared by the
    API's wake-up (eap_api.launcher) and the worker's wait (AC.6), so both always agree."""
    return f"tool_approval:{run_id}"


def waiting_event_type(kind: ApprovalKind) -> str:
    return "tool_approval_waiting" if kind == "tool" else "step_waiting"


class PendingApprovalModel(Base):
    """One approval a run waits (or waited) for. See the module docstring and 0014_approvals."""

    __tablename__ = "pending_approvals"

    tenant_id: Mapped[str] = mapped_column("tenant_id", String, nullable=False)
    run_id: Mapped[str] = mapped_column("run_id", String, nullable=False)
    kind: Mapped[str] = mapped_column("kind", String, nullable=False)
    # The tool call id (kind tool) or the step id (kind step).
    approval_key: Mapped[str] = mapped_column("approval_key", String, nullable=False)
    # The top-level run: a workflow agent step's child run names its workflow run, else the run itself.
    root_run_id: Mapped[str] = mapped_column("root_run_id", String, nullable=False)
    agent_id: Mapped[str | None] = mapped_column("agent_id", String, nullable=True)
    workflow_id: Mapped[str | None] = mapped_column("workflow_id", String, nullable=True)
    tool_name: Mapped[str | None] = mapped_column("tool_name", String, nullable=True)
    prompt: Mapped[str | None] = mapped_column("prompt", Text, nullable=True)
    args: Mapped[dict | None] = mapped_column("args", JSONB, nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        "requested_at", DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    deadline: Mapped[datetime] = mapped_column("deadline", DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column("decided_at", DateTime(timezone=True), nullable=True)
    decision: Mapped[str | None] = mapped_column("decision", String, nullable=True)
    decided_by: Mapped[str | None] = mapped_column("decided_by", String, nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "run_id", "kind", "approval_key", name="pending_approvals_pkey"),
        ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            ["runs.tenant_id", "runs.id"],
            name="fk_pending_approvals_tenant_run",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "root_run_id"],
            ["runs.tenant_id", "runs.id"],
            name="fk_pending_approvals_tenant_root_run",
            ondelete="CASCADE",
        ),
        CheckConstraint(PA_KIND_CHECK, name="ck_pending_approvals_kind"),
        CheckConstraint(PA_TOOL_NAME_CHECK, name="ck_pending_approvals_tool_name"),
        CheckConstraint(PA_DECISION_CHECK, name="ck_pending_approvals_decision"),
        CheckConstraint(PA_DECIDED_CHECK, name="ck_pending_approvals_decided"),
        Index(
            "ix_pending_approvals_tenant_open",
            "tenant_id",
            "requested_at",
            postgresql_where=text("decided_at IS NULL"),
        ),
        Index(
            "ix_pending_approvals_tenant_decided",
            "tenant_id",
            "decided_at",
            postgresql_where=text("decided_at IS NOT NULL"),
        ),
        Index("ix_pending_approvals_tenant_root_run", "tenant_id", "root_run_id"),
    )


def projection_args(args: Any) -> dict[str, Any] | None:
    """The arguments as the projection stores them: None stays None, a dict whose canonical JSON is
    at most 8 KiB is kept, anything larger (or not a JSON object) becomes {"truncated": true}."""
    if args is None:
        return None
    if not isinstance(args, dict):
        return dict(TRUNCATED_ARGS)
    try:
        encoded = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    except (TypeError, ValueError):
        return dict(TRUNCATED_ARGS)
    return args if len(encoded) <= APPROVAL_ARGS_MAX_BYTES else dict(TRUNCATED_ARGS)


def _parse_deadline(value: Any) -> datetime:
    if isinstance(value, datetime):
        deadline = value
    elif isinstance(value, str):
        deadline = datetime.fromisoformat(value)
    else:
        raise ValueError("the waiting event's data needs a `deadline` (datetime or ISO 8601 text)")
    if deadline.tzinfo is None:
        raise ValueError("the approval deadline must be timezone-aware")
    return deadline


def insert_waiting_in_session(
    session,
    *,
    tenant_id: str,
    run_id: str,
    kind: ApprovalKind,
    approval_key: str,
    data: dict[str, Any],
    requested_at: datetime,
) -> None:
    """Insert the open projection row of a waiting event just written in `session` (the caller's
    transaction, which holds the run-row lock). Fields come from the event data (`deadline`, and
    `tool_name` + `args` for a tool, `prompt` for a step) and from the run row (root run, agent,
    workflow). A row already there is kept (ON CONFLICT DO NOTHING)."""
    run = session.execute(
        select(RunModel.parent_run_id, RunModel.agent_id, RunModel.workflow_id).where(
            RunModel.tenant_id == tenant_id, RunModel.id == run_id
        )
    ).one()
    # The root is the top-level run (sub-workflows nest several levels: walk up). A run without a
    # workflow of its own (an agent step) takes its nearest ancestor's.
    root_run_id, workflow_id, parent_id = run_id, run.workflow_id, run.parent_run_id
    for _level in range(MAX_RUN_NESTING):
        if parent_id is None:
            break
        parent = session.execute(
            select(RunModel.parent_run_id, RunModel.workflow_id).where(
                RunModel.tenant_id == tenant_id, RunModel.id == parent_id
            )
        ).one_or_none()
        if parent is None:
            break
        root_run_id = parent_id
        workflow_id = workflow_id or parent.workflow_id
        parent_id = parent.parent_run_id
    values = {
        "tenant_id": tenant_id,
        "run_id": run_id,
        "kind": kind,
        "approval_key": approval_key,
        "root_run_id": root_run_id,
        "agent_id": run.agent_id,
        "workflow_id": workflow_id,
        "tool_name": data.get("tool_name") if kind == "tool" else None,
        "prompt": data.get("prompt") if kind == "step" else None,
        "args": projection_args(data.get("args")) if kind == "tool" else None,
        "requested_at": requested_at,
        "deadline": _parse_deadline(data.get("deadline")),
    }
    session.execute(
        pg_insert(PendingApprovalModel.__table__).values(**values).on_conflict_do_nothing(
            index_elements=["tenant_id", "run_id", "kind", "approval_key"]
        )
    )


def record_decision_in_session(
    session,
    *,
    tenant_id: str,
    run_id: str,
    kind: ApprovalKind,
    approval_key: str,
    event_type: str,
    data: dict[str, Any],
    decided_at: datetime,
) -> bool:
    """Close the open projection row in the decision event's transaction: decision (from the event
    type), decided_at (the event's ts) and decided_by (`data["decided_by"]`, None for a timeout).
    Returns whether a row was closed (False when there is no open row, e.g. a wait written before
    the projection existed and not backfilled)."""
    closed = session.execute(
        update(PendingApprovalModel)
        .where(
            PendingApprovalModel.tenant_id == tenant_id,
            PendingApprovalModel.run_id == run_id,
            PendingApprovalModel.kind == kind,
            PendingApprovalModel.approval_key == approval_key,
            PendingApprovalModel.decided_at.is_(None),
        )
        .values(
            decision=DECISION_BY_EVENT_TYPE[event_type],
            decided_at=decided_at,
            decided_by=data.get("decided_by"),
        )
        .returning(PendingApprovalModel.run_id)
    ).fetchone()
    return closed is not None


# How cancel_run_tree closes a cancelled run tree's open rows (loops D12). The decision CHECK
# (ck_pending_approvals_decision) has no `cancelled` value and this milestone plans no migration
# (D14), so a cancelled wait is closed as `denied` (the call or step never runs), and decided_by
# marks it as the system's cancel, not a person's decision.
CANCELLED_DECISION = "denied"
CANCELLED_DECIDED_BY = "system:run_cancelled"


def close_open_for_tree_in_session(
    session, *, tenant_id: str, root_run_id: str, run_ids: list[str], decided_at: datetime
) -> int:
    """Close every open row of a cancelled run tree in the caller's transaction: rows whose
    `root_run_id` is the tree's root (the root's own and its child runs' approvals) and rows of any
    run in `run_ids`. Tenant-scoped. Writes no decision event: the runs' `end` events already
    end the waits (decisions after `end` are refused). Returns the number of rows closed."""
    closed = session.execute(
        update(PendingApprovalModel)
        .where(
            PendingApprovalModel.tenant_id == tenant_id,
            PendingApprovalModel.decided_at.is_(None),
            or_(PendingApprovalModel.root_run_id == root_run_id, PendingApprovalModel.run_id.in_(run_ids)),
        )
        .values(decision=CANCELLED_DECISION, decided_at=decided_at, decided_by=CANCELLED_DECIDED_BY)
        .returning(PendingApprovalModel.run_id)
        .execution_options(synchronize_session=False)
    ).fetchall()
    return len(closed)


def open_approval_exists(run_table=RunModel) -> Any:
    """SQL: the run (or, for a workflow run, one of its child runs) has an open approval row (the
    `waiting_approval` display status). Correlated to `run_table`.

    Three EXISTS, each on its own index: the run's own rows by the primary key prefix
    (tenant_id, run_id), its descendants' rows by ix_pending_approvals_tenant_root_run (a top-level
    run), and its direct children's rows by ix_runs_parent_run (a sub-workflow run in the middle of
    a tree; it does not see approvals two or more levels below itself).

    A row stays open when its run ends without a decision (failed, needs_attention, or completed
    while waiting): the decision CHECK has no value for "abandoned", and the event log has no
    decision to project. Such rows are ignored here instead of being closed: a child row counts only
    while the child run is not terminal (the run's own rows need no such test, since only a running
    run shows waiting_approval), and ApprovalStore.list hides them from the pending inbox."""
    pa = PendingApprovalModel
    child = aliased(RunModel, name="approval_child_run")
    own = exists().where(
        pa.tenant_id == run_table.tenant_id,
        pa.run_id == run_table.id,
        pa.decided_at.is_(None),
    )
    descendants = (
        select(literal(1))
        .select_from(pa.__table__.join(child, and_(child.tenant_id == pa.tenant_id, child.id == pa.run_id)))
        .where(
            pa.tenant_id == run_table.tenant_id,
            pa.root_run_id == run_table.id,
            pa.run_id != run_table.id,
            pa.decided_at.is_(None),
            child.status.not_in(sorted(TERMINAL_RUN_STATUSES)),
        )
        .exists()
    )
    nested = aliased(RunModel, name="approval_nested_run")
    children = (
        select(literal(1))
        .select_from(pa.__table__.join(nested, and_(nested.tenant_id == pa.tenant_id, nested.id == pa.run_id)))
        .where(
            nested.parent_run_id == run_table.id,
            nested.tenant_id == run_table.tenant_id,
            pa.decided_at.is_(None),
            nested.status.not_in(sorted(TERMINAL_RUN_STATUSES)),
        )
        .exists()
    )
    return or_(own, descendants, children)


# ---------------------------------------------------------------------------- the inbox


@dataclass(frozen=True)
class ApprovalCursor:
    """A position in the inbox order, as an opaque token (URL-safe base64 JSON, like RunCursor).

    Pending rows are ordered (requested_at DESC, run_id DESC, kind DESC, approval_key DESC), decided
    rows (decided_at DESC, ...): `at` is that timestamp. `status` names the list the token belongs
    to: a pending token's `at` is a request time and a decided token's a decision time, so a token
    is only valid for its own list (ApprovalStore.list raises InvalidRunCursor on a mismatch). A
    token only names a position; every query stays tenant-scoped, so a token never reveals another
    tenant's rows."""

    at: datetime
    run_id: str
    kind: str
    approval_key: str
    status: str = "pending"

    @classmethod
    def after(cls, row: dict[str, Any], status: ApprovalStatus) -> ApprovalCursor:
        """The cursor at `row` (an ApprovalStore.list row) for the list with that `status`."""
        at = row["requested_at"] if status == "pending" else row["decided_at"]
        return cls(at, str(row["run_id"]), str(row["kind"]), str(row["approval_key"]), status)

    def encode(self) -> str:
        raw = json.dumps(
            {"t": self.at.isoformat(), "r": self.run_id, "k": self.kind, "a": self.approval_key, "s": self.status},
            separators=(",", ":"),
        )
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, token: str) -> ApprovalCursor:
        # Tool call ids are provider-chosen strings, so the token may run longer than a run cursor.
        if not token or len(token) > 4 * MAX_CURSOR_LENGTH:
            raise InvalidRunCursor("cursor is empty or too long")
        try:
            data = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        except (binascii.Error, ValueError) as exc:
            raise InvalidRunCursor("cursor is not valid") from exc
        if not isinstance(data, dict) or set(data) != {"t", "r", "k", "a", "s"}:
            raise InvalidRunCursor("cursor is not valid")
        if not all(isinstance(data[k], str) for k in ("t", "r", "k", "a", "s")) or data["k"] not in APPROVAL_KINDS:
            raise InvalidRunCursor("cursor is not valid")
        if data["s"] not in ("pending", "decided"):
            raise InvalidRunCursor("cursor is not valid")
        try:
            at = datetime.fromisoformat(data["t"])
        except ValueError as exc:
            raise InvalidRunCursor("cursor is not valid") from exc
        if at.tzinfo is None:
            raise InvalidRunCursor("cursor is not valid")
        return cls(at, data["r"], data["k"], data["a"], data["s"])


def _approval_dict(
    row: PendingApprovalModel, run_status: str | None = None, *facts: Any
) -> dict[str, Any]:
    reminded_at, on_timeout, timeout_next, deadline_reason = facts or (None, None, None, None)
    return {
        "reminded_at": reminded_at,
        "on_timeout": on_timeout,
        "timeout_next": timeout_next,
        "deadline_reason": deadline_reason,
        "tenant_id": row.tenant_id,
        "run_id": row.run_id,
        "kind": row.kind,
        "approval_key": row.approval_key,
        "root_run_id": row.root_run_id,
        "agent_id": row.agent_id,
        "workflow_id": row.workflow_id,
        "tool_name": row.tool_name,
        "prompt": row.prompt,
        "args": row.args,
        "requested_at": row.requested_at,
        "deadline": row.deadline,
        "decided_at": row.decided_at,
        "decision": row.decision,
        "decided_by": row.decided_by,
        "status": "pending" if row.decided_at is None else "decided",
        "run_status": run_status,
    }


class ApprovalStore:
    """Reads of the approvals projection (writes go through EventLog, with their events)."""

    MAX_LIMIT = 200

    def __init__(self, engine):
        self.engine = engine
        self.Session = sessionmaker(bind=engine)

    def list(
        self,
        tenant_id: str,
        status: ApprovalStatus = "pending",
        kind: ApprovalKind | None = None,
        agent_id: str | None = None,
        cursor: ApprovalCursor | str | None = None,
        limit: int = 50,
        visible_agent_ids: Sequence[str] | None = None,
        visible_workflow_ids: Sequence[str] | None = None,
        run_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One page of the tenant's inbox and the next page's cursor (None on the last page).

        `pending`: open rows of runs that are not terminal (a run that ended while waiting no longer
        waits), newest request first. `decided`: rows with a decision, newest decision first.
        `kind` and `agent_id` filter; `run_id` keeps one run's items and those of the runs under it (a row's
        own run or its root_run_id). `cursor` is the previous page's token (or an ApprovalCursor);
        a malformed token raises InvalidRunCursor. `limit` is clamped to 1..200.

        `visible_agent_ids` / `visible_workflow_ids` (per-resource access): only items of a listed workflow, or of a
        listed agent when the item has no workflow; None leaves that side unrestricted."""
        if not tenant_id:
            raise ValueError("tenant_id is required")
        if status not in ("pending", "decided"):
            raise ValueError("status must be 'pending' or 'decided'")
        if kind is not None and kind not in APPROVAL_KINDS:
            raise ValueError("kind must be 'tool' or 'step'")
        if isinstance(cursor, str):
            cursor = ApprovalCursor.decode(cursor)
        if cursor is not None and cursor.status != status:
            raise InvalidRunCursor(f"this cursor belongs to the {cursor.status} list, not the {status} list")
        limit = max(1, min(int(limit), self.MAX_LIMIT))
        pa = PendingApprovalModel
        order_at = pa.requested_at if status == "pending" else pa.decided_at
        query = (
            select(pa, RunModel.status, *_event_columns())
            .join(RunModel, and_(RunModel.tenant_id == pa.tenant_id, RunModel.id == pa.run_id))
            .where(pa.tenant_id == tenant_id)
        )
        if status == "pending":
            query = query.where(pa.decided_at.is_(None), RunModel.status.not_in(sorted(TERMINAL_RUN_STATUSES)))
        else:
            query = query.where(pa.decided_at.is_not(None))
        if kind is not None:
            query = query.where(pa.kind == kind)
        if agent_id is not None:
            query = query.where(pa.agent_id == str(agent_id))
        if run_id is not None:
            query = query.where(or_(pa.run_id == str(run_id), pa.root_run_id == str(run_id)))
        if visible_agent_ids is not None or visible_workflow_ids is not None:
            agent_ok = true() if visible_agent_ids is None else pa.agent_id.in_(list(visible_agent_ids))
            workflow_ok = true() if visible_workflow_ids is None else pa.workflow_id.in_(list(visible_workflow_ids))
            query = query.where(or_(and_(pa.workflow_id.is_not(None), workflow_ok), and_(pa.workflow_id.is_(None), agent_ok)))
        if cursor is not None:
            query = query.where(
                tuple_(order_at, pa.run_id, pa.kind, pa.approval_key)
                < tuple_(cursor.at, cursor.run_id, cursor.kind, cursor.approval_key)
            )
        query = query.order_by(
            order_at.desc(), pa.run_id.desc(), pa.kind.desc(), pa.approval_key.desc()
        ).limit(limit + 1)
        with self.Session() as session:
            rows = [_approval_dict(*found) for found in session.execute(query).all()]
        next_cursor = None
        if len(rows) > limit:
            rows = rows[:limit]
            next_cursor = ApprovalCursor.after(rows[-1], status).encode()
        return rows, next_cursor

    def run_target(self, tenant_id: str, run_id: str) -> tuple[str | None, str | None] | None:
        """`(agent_id, workflow_id)` an approval of this run belongs to: the workflow run's workflow, or for an agent
        run its agent (and its parent's workflow when it is a workflow's step). None: unknown run or another tenant's."""
        with self.Session() as session:
            run = session.execute(
                select(RunModel.parent_run_id, RunModel.agent_id, RunModel.workflow_id).where(
                    RunModel.tenant_id == tenant_id, RunModel.id == str(run_id)
                )
            ).one_or_none()
            if run is None:
                return None
            workflow_id = run.workflow_id
            if workflow_id is None and run.parent_run_id is not None:
                workflow_id = session.execute(
                    select(RunModel.workflow_id).where(RunModel.tenant_id == tenant_id, RunModel.id == run.parent_run_id)
                ).scalar_one_or_none()
            return run.agent_id, workflow_id

    def is_agent_run_tree(self, tenant_id: str, run_id: str) -> bool:
        """Whether the run and every run above it are agent runs: a turn or a sub-agent of one, never a workflow run,
        a step of one or an eval. An unknown run is not."""
        next_id: str | None = str(run_id)
        seen: set[str] = set()
        with self.Session() as session:
            while next_id is not None and next_id not in seen:
                seen.add(next_id)
                row = session.execute(
                    select(RunModel.kind, RunModel.parent_run_id).where(
                        RunModel.tenant_id == tenant_id, RunModel.id == next_id
                    )
                ).one_or_none()
                if row is None or row.kind != "agent":
                    return False
                next_id = row.parent_run_id
        return True

    def run_starting_key(self, tenant_id: str, run_id: str) -> str | None:
        """The API key that started the run (itself or through a parent run), or None."""
        from eap_run_store.store import starting_key

        with self.Session() as session:
            row = session.execute(
                select(RunModel.started_by_key, RunModel.started_by_kind, RunModel.principal).where(
                    RunModel.tenant_id == tenant_id, RunModel.id == str(run_id)
                )
            ).one_or_none()
        return None if row is None else starting_key(row.started_by_key, row.started_by_kind, row.principal)

    def get(self, tenant_id: str, run_id: str, kind: ApprovalKind, approval_key: str) -> dict[str, Any] | None:
        """One projection row, or None (unknown, or another tenant's)."""
        pa = PendingApprovalModel
        with self.Session() as session:
            found = session.execute(
                select(pa, RunModel.status, *_event_columns())
                .join(RunModel, and_(RunModel.tenant_id == pa.tenant_id, RunModel.id == pa.run_id))
                .where(
                    pa.tenant_id == tenant_id,
                    pa.run_id == str(run_id),
                    pa.kind == kind,
                    pa.approval_key == approval_key,
                )
            ).one_or_none()
            return None if found is None else _approval_dict(*found)

    def list_for_run(self, tenant_id: str, run_id: str, *, open_only: bool = False) -> list[dict[str, Any]]:
        """The rows of a run and, for a workflow run, of its child runs (all of them for a top-level run,
        root_run_id; a sub-workflow run in the middle of a tree lists its direct children's), oldest first."""
        pa = PendingApprovalModel
        query = (
            select(pa, RunModel.status, *_event_columns())
            .join(RunModel, and_(RunModel.tenant_id == pa.tenant_id, RunModel.id == pa.run_id))
            .where(
                pa.tenant_id == tenant_id,
                or_(
                    pa.run_id == str(run_id), pa.root_run_id == str(run_id),
                    pa.run_id.in_(select(RunModel.id).where(
                        RunModel.tenant_id == tenant_id, RunModel.parent_run_id == str(run_id)
                    ).correlate(None)),
                ),
            )
        )
        if open_only:
            query = query.where(pa.decided_at.is_(None))
        query = query.order_by(pa.requested_at, pa.run_id, pa.kind, pa.approval_key)
        with self.Session() as session:
            return [_approval_dict(*found) for found in session.execute(query).all()]


__all__ = [
    "APPROVAL_ARGS_MAX_BYTES",
    "APPROVAL_DECISIONS",
    "CANCELLED_DECIDED_BY",
    "CANCELLED_DECISION",
    "APPROVAL_KINDS",
    "ApprovalCursor",
    "ApprovalStore",
    "DECISION_BY_EVENT_TYPE",
    "close_open_for_tree_in_session",
    "PendingApprovalModel",
    "STEP_DECISION_TYPES",
    "TOOL_DECISION_TYPES",
    "decision_event_key",
    "insert_waiting_in_session",
    "open_approval_exists",
    "projection_args",
    "record_decision_in_session",
    "reminder_event_key",
    "tool_approval_topic",
    "waiting_event_key",
    "waiting_event_type",
]
