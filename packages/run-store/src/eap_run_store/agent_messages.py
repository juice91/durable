"""Messages between a supervising run and the agent runs it started in the background (0052_agent_messages,
docs/agents/communication.md): the tables and `AgentMessageStore`. All SQL of both tables lives here.

    link            written with the child run: which run (and conversation) started it
    send            check that the caller owns the child, then store one queued message and the sender's event
    claim           a running run's safe point: take what waits for it, keyed by (run, model request)
    waiting_threads child threads that are idle with messages waiting
    reopen          one transaction: the child's follow-up turn carries them
    unstarted_turns follow-up turns still queued: the caller hands each to the orchestrator

A thread is a run and, once it has a conversation, that conversation's turns. The message id (the sender run and tool
call) and the claim of a `queued` row under the link's row lock make every message happen once, however often any of
these is repeated. Every query filters by tenant, except the worker's two scans (`waiting_threads`, `unstarted_turns`).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    and_,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_run_store.actor import RunActor
from eap_run_store.audit import AuditEntry, add_in_session as audit_in_session
from eap_run_store.run_subscriptions import subscribe_to_child_in_session
from eap_run_store.store import (
    TERMINAL_RUN_STATUSES,
    Base,
    ConversationModel,
    RunModel,
    RunStore,
    TurnInProgress,
    _run_dict,
    _run_select,
    append_event_in_session,
    auto_title,
    starting_key,
)
from eap_schemas.agent_messages import (
    CHILD_CANCELLED,
    ESCALATED_DEADLINE,
    ESCALATED_FORBIDDEN,
    ESCALATED_NEEDS_PERSON,
    ESCALATED_PARENT_GONE,
    EXPIRED,
    MAX_QUESTIONS_PER_RUN,
    MAX_QUEUED_PER_THREAD,
    MAX_SENDS_PER_RUN,
    MESSAGE_TTL_HOURS,
    QUESTION_CLOSED,
    QUESTION_LIMIT,
    QUESTION_NOT_AVAILABLE,
    QUEUE_FULL,
    RATE_LIMITED,
    SEND_LIMIT,
    UNKNOWN_CHILD,
    UNKNOWN_QUESTION,
    notice_id,
    reply_id,
    body_problem,
    event_key,
    follow_up_input,
    follow_up_turn_run_id,
    message_id,
)
from eap_schemas.run_ids import DERIVED_RUN_MISMATCH
from eap_schemas.run_subscriptions import child_notice

QUEUED, DELIVERED, UNDELIVERABLE = "queued", "delivered", "undeliverable"
TO_CHILD, TO_PARENT = "to_child", "to_parent"
ROUTE_PARENT, ROUTE_PERSON = "parent", "person"
MESSAGE_RESOURCE = "agent_message"
_FOLLOW_UP_TITLE = "Follow-up: "
# What a person is shown of a child: its latest messages and the start of its task.
MAX_SHOWN_MESSAGES = 50
MAX_TASK_CHARS = 500


class AgentLinkModel(Base):
    __tablename__ = "agent_links"

    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    child_run_id: Mapped[str] = mapped_column(String, nullable=False)
    parent_run_id: Mapped[str] = mapped_column(String, nullable=False)
    parent_conversation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    child_agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    child_conversation_id: Mapped[str | None] = mapped_column(String, nullable=True)
    child_workflow_id: Mapped[str | None] = mapped_column(String, nullable=True)  # 0054: a workflow child
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "child_run_id", name="agent_links_pkey"),
        Index("ix_agent_links_parent_run", "tenant_id", "parent_run_id"),
        Index(
            "ix_agent_links_parent_conversation", "tenant_id", "parent_conversation_id",
            postgresql_where=text("parent_conversation_id IS NOT NULL"),
        ),
        Index(
            "ix_agent_links_child_conversation", "tenant_id", "child_conversation_id",
            postgresql_where=text("child_conversation_id IS NOT NULL"),
        ),
    )


class AgentMessageModel(Base):
    __tablename__ = "agent_messages"

    tenant_id: Mapped[str] = mapped_column(String, nullable=False)
    id: Mapped[str] = mapped_column(String, nullable=False)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), nullable=False)
    child_run_id: Mapped[str] = mapped_column(String, nullable=False)
    direction: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    sender_run_id: Mapped[str] = mapped_column(String, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str | None] = mapped_column(String, nullable=True)
    delivered_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # The model request whose safe point took it; NULL for one a turn's input carried.
    delivered_request: Mapped[int | None] = mapped_column(Integer, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 0053: a question waits for its `parent`, then a `person`; the parent's deadline; the question a reply answers.
    route: Mapped[str | None] = mapped_column(String, nullable=True)
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reply_to: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

    __table_args__ = (
        PrimaryKeyConstraint("tenant_id", "id", name="agent_messages_pkey"),
        CheckConstraint("direction IN ('to_child', 'to_parent')", name="ck_agent_messages_direction"),
        CheckConstraint("kind IN ('send', 'question', 'reply', 'notice')", name="ck_agent_messages_kind"),
        CheckConstraint("state IN ('queued', 'delivered', 'undeliverable')", name="ck_agent_messages_state"),
        Index("ix_agent_messages_child", "tenant_id", "child_run_id", "seq"),
        Index("ix_agent_messages_sender", "tenant_id", "sender_run_id"),
        Index(
            "ix_agent_messages_delivered", "tenant_id", "delivered_run_id",
            postgresql_where=text("delivered_run_id IS NOT NULL"),
        ),
        Index("ix_agent_messages_queued", "seq", postgresql_where=text("state = 'queued'")),
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _message(row: AgentMessageModel) -> dict[str, Any]:
    return {
        "id": row.id, "child_run_id": row.child_run_id, "direction": row.direction, "kind": row.kind,
        "sender_run_id": row.sender_run_id, "body": row.body, "state": row.state, "reason": row.reason,
        "delivered_run_id": row.delivered_run_id, "delivered_request": row.delivered_request,
        "delivered_at": row.delivered_at, "created_at": row.created_at, "route": row.route,
        "reply_to": row.reply_to,
    }


def _clip_task(text_: str | None) -> str | None:
    if text_ is None or len(text_) <= MAX_TASK_CHARS:
        return text_
    return text_[:MAX_TASK_CHARS - 1] + "…"


def _identity(run: RunModel) -> tuple[str | None, str | None]:
    """Who a run acts as, for ownership: the person (or whom it acts for) and the API key that started it."""
    return run.on_behalf_of, starting_key(run.started_by_key, run.started_by_kind, run.principal)


def _refused(code: str) -> dict[str, Any]:
    return {"ok": False, "code": code}


def link_child_in_session(
    session, tenant_id: str, parent_run_id: str, child_run_id: str, child_agent_id: str | None = None,
    child_workflow_id: str | None = None,
) -> None:
    """Record that `parent_run_id` started `child_run_id` (an agent or a workflow run) in the background, and, when
    the parent is a conversation turn, subscribe that conversation to the child's end. Idempotent."""
    if (child_agent_id is None) == (child_workflow_id is None):
        raise ValueError("a child is an agent run or a workflow run")
    parent = session.scalars(
        select(RunModel).where(RunModel.tenant_id == tenant_id, RunModel.id == str(parent_run_id))
    ).first()
    conversation = None if parent is None else parent.conversation_id
    session.execute(
        pg_insert(AgentLinkModel)
        .values(
            tenant_id=tenant_id, child_run_id=str(child_run_id), parent_run_id=str(parent_run_id),
            parent_conversation_id=conversation,
            child_agent_id=None if child_agent_id is None else str(child_agent_id),
            child_workflow_id=None if child_workflow_id is None else str(child_workflow_id), created_at=_now(),
        )
        .on_conflict_do_nothing()
    )
    if conversation is None:
        return
    on_behalf_of, key_id = _identity(parent)
    subscribe_to_child_in_session(
        session, tenant_id, conversation_id=conversation, agent_id=parent.agent_id, child_run_id=str(child_run_id),
        child_agent_id=child_agent_id, child_workflow_id=child_workflow_id, on_behalf_of=on_behalf_of,
        key_id=key_id, principal=parent.principal or f"run:{parent.id}",
    )


class AgentMessageStore:
    def __init__(self, engine: Any):
        self.engine = engine
        self.Session = sessionmaker(bind=engine)

    # ------------------------------------------------------------------------------- links

    def link_child(
        self, tenant_id: str, parent_run_id: str, child_run_id: str, child_agent_id: str | None = None,
        *, child_workflow_id: str | None = None,
    ) -> None:
        with self.Session() as session:
            link_child_in_session(
                session, tenant_id, parent_run_id, child_run_id, child_agent_id, child_workflow_id
            )
            session.commit()

    def is_background_child(self, tenant_id: str, run_id: str) -> bool:
        """Whether this run was started in the background by a run that does not wait for it."""
        with self.Session() as session:
            return session.get(AgentLinkModel, (tenant_id, str(run_id))) is not None

    def original_child(self, tenant_id: str, conversation_id: str) -> str | None:
        """The child run whose conversation this is, or None for any other conversation."""
        with self.Session() as session:
            return session.scalar(
                select(AgentLinkModel.child_run_id).where(
                    AgentLinkModel.tenant_id == tenant_id, AgentLinkModel.child_conversation_id == str(conversation_id)
                )
            )

    def _run(self, session, tenant_id: str, run_id: str) -> RunModel | None:
        return session.scalars(
            select(RunModel).where(RunModel.tenant_id == tenant_id, RunModel.id == str(run_id))
        ).first()

    def _child_links(self, session, tenant_id: str, run: RunModel, *, lock: bool = False) -> list[AgentLinkModel]:
        """The links whose child thread `run` belongs to."""
        match = AgentLinkModel.child_run_id == run.id
        if run.conversation_id is not None:
            match = or_(match, AgentLinkModel.child_conversation_id == run.conversation_id)
        statement = select(AgentLinkModel).where(AgentLinkModel.tenant_id == tenant_id, match)
        statement = statement.order_by(AgentLinkModel.child_run_id)
        return list(session.scalars(statement.with_for_update() if lock else statement))

    def _parent_links(self, session, tenant_id: str, run: RunModel, *, lock: bool = False) -> list[AgentLinkModel]:
        """The links whose parent thread `run` belongs to."""
        match = AgentLinkModel.parent_run_id == run.id
        if run.conversation_id is not None:
            match = or_(match, AgentLinkModel.parent_conversation_id == run.conversation_id)
        statement = select(AgentLinkModel).where(AgentLinkModel.tenant_id == tenant_id, match)
        statement = statement.order_by(AgentLinkModel.child_run_id)
        return list(session.scalars(statement.with_for_update() if lock else statement))

    def is_child(self, tenant_id: str, run_id: str) -> bool:
        """Whether this run belongs to a linked agent child's thread (it may ask its parent)."""
        return self.has_inbox(tenant_id, run_id)

    def has_inbox(self, tenant_id: str, run_id: str) -> bool:
        """Whether the run belongs to a child's thread, so a parent's messages can reach it at its safe points."""
        with self.Session() as session:
            run = self._run(session, tenant_id, run_id)
            return run is not None and bool(self._child_links(session, tenant_id, run))

    def _thread(self, session, link: AgentLinkModel) -> list[RunModel]:
        """The child's runs, oldest first."""
        match = RunModel.id == link.child_run_id
        if link.child_conversation_id is not None:
            match = or_(match, RunModel.conversation_id == link.child_conversation_id)
        return list(session.scalars(
            select(RunModel).where(RunModel.tenant_id == link.tenant_id, match)
            .order_by(RunModel.turn.nulls_first(), RunModel.created_at, RunModel.id)
        ))

    def _cancelled(self, session, run: RunModel) -> bool:
        code = session.execute(
            text("SELECT data->>'error_code' FROM execution_events"
                 " WHERE tenant_id = :t AND run_id = :r AND event_key = 'end'"),
            {"t": run.tenant_id, "r": run.id},
        ).scalar_one_or_none()
        return code == "run_cancelled"

    # ------------------------------------------------------------------------------- send

    def send(
        self, tenant_id: str, *, sender_run_id: str, tool_call_id: str, child_run_id: str, body: str
    ) -> dict[str, Any]:
        """Queue one message to a child: `{ok: True, message_id}` or `{ok: False, code}`. The caller must be the run
        that started the child, or a later turn of that run's conversation, acting as the same identity; anything else
        is UNKNOWN_CHILD. The same tool call is the same message."""
        problem = body_problem(body)
        if problem is not None:
            return _refused(problem)
        try:
            child = str(uuid.UUID(str(child_run_id).strip()))
        except ValueError:
            return _refused(UNKNOWN_CHILD)
        mid = message_id(sender_run_id, tool_call_id)
        with self.Session() as session:
            link = session.scalars(
                select(AgentLinkModel)
                .where(AgentLinkModel.tenant_id == tenant_id, AgentLinkModel.child_run_id == child)
                .with_for_update()
            ).first()
            sender = self._run(session, tenant_id, sender_run_id)
            if link is None or sender is None or link.child_agent_id is None:
                return _refused(UNKNOWN_CHILD)
            owns = sender.id == link.parent_run_id or (
                sender.conversation_id is not None and sender.conversation_id == link.parent_conversation_id
            )
            original = self._run(session, tenant_id, child)
            if not owns or original is None or _identity(sender) != _identity(original):
                return _refused(UNKNOWN_CHILD)
            if session.get(AgentMessageModel, (tenant_id, mid)) is not None:
                return {"ok": True, "message_id": mid}
            if self._cancelled(session, self._thread(session, link)[-1]):
                return _refused(CHILD_CANCELLED)
            model = AgentMessageModel
            waiting = session.scalar(select(func.count()).select_from(model).where(
                model.tenant_id == tenant_id, model.child_run_id == child, model.direction == TO_CHILD,
                model.kind == "send", model.state == QUEUED,
            ))
            if waiting >= MAX_QUEUED_PER_THREAD:
                return _refused(QUEUE_FULL)
            sent = session.scalar(select(func.count()).select_from(model).where(
                model.tenant_id == tenant_id, model.sender_run_id == sender.id, model.kind == "send",
            ))
            if sent >= MAX_SENDS_PER_RUN:
                return _refused(SEND_LIMIT)
            now = _now()
            session.add(AgentMessageModel(
                tenant_id=tenant_id, id=mid, child_run_id=child, direction=TO_CHILD, kind="send",
                sender_run_id=sender.id, body=body, state=QUEUED, created_at=now, updated_at=now,
            ))
            session.flush()
            append_event_in_session(
                session, tenant_id, sender.id, event_key(mid, "sent"), "agent_message_sent",
                {"message_id": mid, "kind": "send", "direction": TO_CHILD, "peer_run_id": child, "body": body},
            )
            session.commit()
        return {"ok": True, "message_id": mid}

    # ------------------------------------------------------------------------------- the safe point

    def claim(self, tenant_id: str, run_id: str, request: int) -> list[dict[str, Any]]:
        """What model request `request` of a run receives, claimed in one transaction; a repeated call (a step re-run
        after a crash) returns the same messages. For request 0 it also returns the ones the run's input carried
        (`in_input`), which the run only records. An ended run takes nothing."""
        model = AgentMessageModel
        with self.Session() as session:
            run = self._run(session, tenant_id, run_id)
            if run is None or run.status in TERMINAL_RUN_STATUSES:
                return []
            links = self._child_links(session, tenant_id, run, lock=True)
            parents = self._parent_links(session, tenant_id, run, lock=True)
            # A reply is not delivered here: it is the result of the ask_parent call that waits for it.
            mine = (model.tenant_id == tenant_id, model.delivered_run_id == run.id, model.kind != "reply")
            carried = []
            if request == 0:
                carried = [
                    {**_message(row), "in_input": True}
                    for row in session.scalars(
                        select(model).where(*mine, model.delivered_request.is_(None)).order_by(model.seq)
                    )
                ]
            taken = list(session.scalars(select(model).where(*mine, model.delivered_request == request).order_by(model.seq)))
            if not taken and (links or parents):
                from_parent = and_(
                    model.direction == TO_CHILD, model.kind == "send",
                    model.child_run_id.in_([link.child_run_id for link in self._owned(session, run, links)]),
                )
                from_children = and_(
                    model.direction == TO_PARENT, model.kind != "reply",
                    or_(model.route.is_(None), model.route == ROUTE_PARENT),
                    model.child_run_id.in_([link.child_run_id for link in self._owned(session, run, parents)]),
                )
                taken = list(session.scalars(
                    select(model)
                    .where(model.tenant_id == tenant_id, model.state == QUEUED, or_(from_parent, from_children))
                    .order_by(model.seq)
                    .with_for_update()
                ))
                now = _now()
                for row in taken:
                    row.state, row.delivered_run_id, row.delivered_request = DELIVERED, run.id, request
                    row.delivered_at = row.updated_at = now
            found = [*carried, *(_message(row) for row in taken)]
            session.commit()
        return found

    def _owned(self, session, run: RunModel, links: list[AgentLinkModel]) -> list[AgentLinkModel]:
        """The links whose child acts as the same identity as `run`: only such a run may read the parent's messages."""
        found = []
        for link in links:
            original = self._run(session, link.tenant_id, link.child_run_id)
            if original is not None and _identity(original) == _identity(run):
                found.append(link)
        return found

    # ------------------------------------------------------------------------------- reopening a child

    def waiting_threads(self, limit: int = 100, tenant_id: str | None = None) -> list[dict[str, Any]]:
        """Child threads with messages waiting and no run under way, longest waiting first. Each: tenant_id,
        child_run_id, message_id (the oldest waiting, what the permission check names)."""
        with self.Session() as session:
            rows = session.execute(_WAITING, {"tenant": tenant_id, "limit": limit}).all()
        return [{"tenant_id": r.tenant_id, "child_run_id": r.child_run_id, "message_id": r.message_id} for r in rows]

    def authorization_subject(self, tenant_id: str, mid: str) -> dict[str, Any] | None:
        """What the permission check of a turn for this message asks about: the identity of its sender and the agent
        the turn would run. None for an unknown message."""
        with self.Session() as session:
            row = session.get(AgentMessageModel, (tenant_id, str(mid)))
            if row is None:
                return None
            link = session.get(AgentLinkModel, (tenant_id, row.child_run_id))
            sender = self._run(session, tenant_id, row.sender_run_id)
            if link is None or sender is None:
                return None
            agent_id = link.child_agent_id
            if row.direction == TO_PARENT:
                parent = self._run(session, tenant_id, link.parent_run_id)
                if parent is None:
                    return None
                agent_id = parent.agent_id
            on_behalf_of, key_id = _identity(sender)
            return {
                "agent_id": agent_id, "on_behalf_of": on_behalf_of, "key_id": key_id,
                "sender_run_id": sender.id,
            }

    def _give_up(self, session, tenant_id: str, rows: Sequence[AgentMessageModel], reason: str) -> None:
        now = _now()
        for row in rows:
            row.state, row.reason, row.updated_at = UNDELIVERABLE, reason, now
            append_event_in_session(
                session, tenant_id, row.sender_run_id, event_key(row.id, "undelivered"), "agent_message_undelivered",
                {"message_id": row.id, "reason": reason},
            )
            audit_in_session(session, AuditEntry(
                tenant_id=tenant_id, actor_kind="service", actor_subject=row.sender_run_id,
                action="agent_message.deliver", outcome="denied", resource_kind=MESSAGE_RESOURCE, resource_id=row.id,
                run_id=row.sender_run_id, detail={"reason": reason},
            ))

    def expire(self, *, ttl: timedelta = timedelta(hours=MESSAGE_TTL_HOURS), limit: int = 100,
               tenant_id: str | None = None) -> int:
        """Give up on messages that waited longer than `ttl`."""
        model = AgentMessageModel
        statement = (
            # Questions have their own deadlines, and then a person.
            select(model).where(model.state == QUEUED, model.kind == "send", model.created_at <= _now() - ttl)
            .order_by(model.seq).limit(limit).with_for_update(skip_locked=True)
        )
        if tenant_id is not None:
            statement = statement.where(model.tenant_id == tenant_id)
        with self.Session() as session:
            rows = list(session.scalars(statement))
            for row in rows:
                self._give_up(session, row.tenant_id, [row], EXPIRED)
            session.commit()
        return len(rows)

    def reopen(
        self, tenant_id: str, child_run_id: str, *, message: str, refusal: str | None, roles: Sequence[str] | None,
        max_turns_per_hour: int,
    ) -> str:
        """Start the follow-up turn of an idle child with everything waiting for it. `message` is the one whose sender
        the permission check just answered for (`refusal`, or the person's current `roles`; the turn acts with them).
        Returns `started`, `undeliverable`, `busy` (a run of the thread is under way) or `none`."""
        model = AgentMessageModel
        runs = RunStore(self.engine)
        with self.Session() as session:
            link = session.scalars(
                select(AgentLinkModel)
                .where(AgentLinkModel.tenant_id == tenant_id, AgentLinkModel.child_run_id == str(child_run_id))
                .with_for_update(skip_locked=True)
            ).first()
            if link is None:
                return "none"
            waiting = list(session.scalars(
                select(model)
                .where(model.tenant_id == tenant_id, model.child_run_id == link.child_run_id,
                       model.direction == TO_CHILD, model.kind == "send", model.state == QUEUED)
                .order_by(model.seq).with_for_update()
            ))
            if not waiting or waiting[0].id != str(message):  # changed since the check: the next tick asks again
                return "none"
            thread = self._thread(session, link)
            if not thread:
                return "none"
            if any(run.status not in TERMINAL_RUN_STATUSES for run in thread):
                return "busy"
            original, latest = thread[0], thread[-1]
            turn_id = follow_up_turn_run_id(waiting[0].id)
            # The turn is created in this transaction only: a run that already has its derived id is not this one. The
            # message that names it is given up; later ones name another turn.
            if session.get(RunModel, turn_id) is not None:
                self._give_up(session, tenant_id, waiting[:1], DERIVED_RUN_MISMATCH)
                session.commit()
                return UNDELIVERABLE
            reason = refusal
            if reason is None and self._cancelled(session, latest):
                reason = CHILD_CANCELLED
            if reason is None:
                agent = session.execute(
                    text("SELECT archived FROM agents WHERE id = :a AND tenant_id = :t FOR SHARE"),
                    {"a": link.child_agent_id, "t": tenant_id},
                ).first()
                reason = "agent_deleted" if agent is None else "agent_archived" if agent.archived else None
            if reason is None and link.child_conversation_id is not None:
                recent = session.scalar(
                    select(func.count(func.distinct(model.delivered_run_id))).where(
                        model.tenant_id == tenant_id, model.child_run_id == link.child_run_id,
                        model.direction == TO_CHILD, model.kind == "send", model.delivered_request.is_(None),
                        model.delivered_at > _now() - timedelta(hours=1),
                    )
                )
                if recent >= max_turns_per_hour:
                    reason = RATE_LIMITED
            if reason is not None:
                self._give_up(session, tenant_id, waiting, reason)
                session.commit()
                return UNDELIVERABLE
            sender = self._run(session, tenant_id, waiting[0].sender_run_id)
            assert sender is not None  # the permission check just read it
            on_behalf_of, key_id = _identity(sender)
            if link.child_conversation_id is None:
                conversation_id = str(uuid.uuid4())
                title = auto_title(_FOLLOW_UP_TITLE + (original.input or ""))
                session.add(ConversationModel(
                    id=conversation_id, tenant_id=tenant_id, agent_id=link.child_agent_id, title=title,
                ))
                session.flush()
                original.conversation_id, original.turn = conversation_id, 1
                link.child_conversation_id = conversation_id
                session.flush()
            messages = [_message(row) for row in waiting]
            unfinished = None if latest.status == "completed" else latest.input
            try:
                _, created = runs.within(session).create_turn(
                    tenant_id, link.child_conversation_id, original.agent_version,
                    follow_up_input(messages, unfinished), uuid.UUID(turn_id), traceparent=sender.traceparent,
                    actor=RunActor(
                        kind="run", subject=sender.id, on_behalf_of=on_behalf_of,
                        roles=None if on_behalf_of is None else tuple(sorted(roles or ())), key_id=key_id,
                    ),
                )
            except TurnInProgress:
                return "busy"
            if not created:  # taken since the check above: nothing is written, the next tick decides
                return "none"
            if original.grant_set is not None:  # reopening never widens what the child may use
                turn = self._run(session, tenant_id, turn_id)
                assert turn is not None
                turn.grant_set = original.grant_set
            now = _now()
            for row in waiting:
                row.state, row.delivered_run_id, row.delivered_at, row.updated_at = DELIVERED, turn_id, now, now
            audit_in_session(session, AuditEntry(
                tenant_id=tenant_id, actor_kind="service", actor_subject=sender.id, action="agent_message.deliver",
                outcome="success", resource_kind=MESSAGE_RESOURCE, resource_id=waiting[0].id, run_id=turn_id,
                detail={"count": len(waiting)},
            ))
            session.commit()
            return "started"

    def unstarted_turns(
        self, *, horizon: timedelta = timedelta(days=1), limit: int = 200, tenant_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Follow-up turns still `queued`, oldest first (handing the orchestrator one it has is a no-op)."""
        with self.Session() as session:
            rows = session.execute(
                _UNSTARTED, {"newer_than": _now() - horizon, "tenant": tenant_id, "limit": limit}
            ).all()
        return [
            {"run_id": r.run_id, "tenant_id": r.tenant_id, "agent_id": r.agent_id, "version": r.version,
             "spec_json": json.dumps(r.spec), "input": r.input}
            for r in rows
        ]

    # ------------------------------------------------------------------------------- ask and reply

    def _parent_gone(self, session, link: AgentLinkModel) -> bool:
        """Nobody on the parent's side can read a question: the parent run ended and it has no conversation, or the
        conversation was deleted."""
        if link.parent_conversation_id is not None:
            return session.get(ConversationModel, link.parent_conversation_id) is None
        parent = self._run(session, link.tenant_id, link.parent_run_id)
        return parent is None or parent.status in TERMINAL_RUN_STATUSES

    def _escalate_in_session(self, session, question: AgentMessageModel, reason: str) -> None:
        now = _now()
        question.route, question.updated_at = ROUTE_PERSON, now
        if question.state == QUEUED:
            question.state, question.reason = UNDELIVERABLE, reason
        append_event_in_session(
            session, question.tenant_id, question.sender_run_id, event_key(question.id, "escalated"),
            "agent_question_escalated", {"message_id": question.id, "reason": reason},
        )

    def ask(
        self, tenant_id: str, *, run_id: str, tool_call_id: str, question: str, needs_person: bool,
        reply_timeout: timedelta,
    ) -> dict[str, Any]:
        """Record a child's question: `{ok: True, message_id, route, deadline}` or `{ok: False, code}`. It waits for
        the parent, or goes to a person at once (`needs_person`, or nobody on the parent's side can read it)."""
        problem = body_problem(question)
        if problem is not None:
            return _refused(problem)
        mid = message_id(run_id, tool_call_id)
        with self.Session() as session:
            run = self._run(session, tenant_id, run_id)
            links = [] if run is None else self._child_links(session, tenant_id, run, lock=True)
            if run is None or not links:
                return _refused(QUESTION_NOT_AVAILABLE)
            link = links[0]
            row = session.get(AgentMessageModel, (tenant_id, mid))
            if row is None:
                asked = session.scalar(select(func.count()).select_from(AgentMessageModel).where(
                    AgentMessageModel.tenant_id == tenant_id, AgentMessageModel.sender_run_id == run.id,
                    AgentMessageModel.kind == "question",
                ))
                if asked >= MAX_QUESTIONS_PER_RUN:
                    return _refused(QUESTION_LIMIT)
                now = _now()
                row = AgentMessageModel(
                    tenant_id=tenant_id, id=mid, child_run_id=link.child_run_id, direction=TO_PARENT,
                    kind="question", sender_run_id=run.id, body=question, state=QUEUED, route=ROUTE_PARENT,
                    deadline=now + reply_timeout, created_at=now, updated_at=now,
                )
                session.add(row)
                session.flush()
                append_event_in_session(
                    session, tenant_id, run.id, event_key(mid, "sent"), "agent_message_sent",
                    {"message_id": mid, "kind": "question", "direction": TO_PARENT,
                     "peer_run_id": link.parent_run_id, "body": question},
                )
                reason = ESCALATED_NEEDS_PERSON if needs_person else (
                    ESCALATED_PARENT_GONE if self._parent_gone(session, link) else None
                )
                if reason is not None:
                    self._escalate_in_session(session, row, reason)
            found = {"ok": True, "message_id": mid, "route": row.route, "deadline": row.deadline.timestamp()}
            session.commit()
        return found

    def _question(self, session, tenant_id: str, mid: str) -> AgentMessageModel | None:
        row = session.scalars(
            select(AgentMessageModel)
            .where(AgentMessageModel.tenant_id == tenant_id, AgentMessageModel.id == str(mid))
            .with_for_update()
        ).first()
        return row if row is not None and row.kind == "question" else None

    def reply(
        self, tenant_id: str, *, sender_run_id: str, question_id: str, body: str
    ) -> dict[str, Any]:
        """The parent's answer: `{ok: True, message_id, child_run_id}` (the run to wake) or `{ok: False, code}`. Only
        the parent run, or a turn of its conversation, acting as the child's identity may answer, once, while the
        question waits for the parent."""
        problem = body_problem(body)
        if problem is not None:
            return _refused(problem)
        try:
            qid = str(uuid.UUID(str(question_id).strip()))
        except ValueError:
            return _refused(UNKNOWN_QUESTION)
        with self.Session() as session:
            question = self._question(session, tenant_id, qid)
            sender = self._run(session, tenant_id, sender_run_id)
            link = None if question is None else session.get(AgentLinkModel, (tenant_id, question.child_run_id))
            if question is None or sender is None or link is None:
                return _refused(UNKNOWN_QUESTION)
            owns = sender.id == link.parent_run_id or (
                sender.conversation_id is not None and sender.conversation_id == link.parent_conversation_id
            )
            asking = self._run(session, tenant_id, question.sender_run_id)
            if not owns or asking is None or _identity(sender) != _identity(asking):
                return _refused(UNKNOWN_QUESTION)
            rid = reply_id(qid)
            answered = {"ok": True, "message_id": rid, "child_run_id": asking.id}
            existing = session.get(AgentMessageModel, (tenant_id, rid))
            if existing is not None:  # the same call again (a replayed step) says so; anyone else is too late
                return answered if (existing.sender_run_id, existing.body) == (sender.id, body) else _refused(
                    QUESTION_CLOSED
                )
            if question.route != ROUTE_PARENT or asking.status in TERMINAL_RUN_STATUSES:
                return _refused(QUESTION_CLOSED)
            now = _now()
            session.add(AgentMessageModel(
                tenant_id=tenant_id, id=rid, child_run_id=question.child_run_id, direction=TO_CHILD, kind="reply",
                sender_run_id=sender.id, body=body, state=QUEUED, reply_to=qid, created_at=now, updated_at=now,
            ))
            if question.state == QUEUED:  # answered before a safe point showed it
                question.state, question.delivered_run_id = DELIVERED, sender.id
                question.delivered_at = question.updated_at = now
            session.flush()
            append_event_in_session(
                session, tenant_id, sender.id, event_key(rid, "sent"), "agent_message_sent",
                {"message_id": rid, "kind": "reply", "direction": TO_CHILD, "peer_run_id": asking.id, "body": body},
            )
            session.commit()
        return answered

    def poll_question(self, tenant_id: str, question_id: str, *, expired: bool) -> dict[str, Any]:
        """Where the asking run's question stands: `answered` (with the reply, now delivered to it), `person` (why),
        or `waiting`. `expired`: the parent's deadline passed, so an unanswered question goes to a person."""
        with self.Session() as session:
            question = self._question(session, tenant_id, question_id)
            if question is None:
                raise ValueError("unknown question")
            reply = session.get(AgentMessageModel, (tenant_id, reply_id(question.id)))
            if reply is not None:
                if reply.state == QUEUED:
                    now = _now()
                    reply.state, reply.delivered_run_id = DELIVERED, question.sender_run_id
                    reply.delivered_at = reply.updated_at = now
                found = {"status": "answered", "message_id": reply.id, "body": reply.body,
                         "sender_run_id": reply.sender_run_id, "child_run_id": reply.child_run_id}
            else:
                if question.route == ROUTE_PARENT and expired:
                    self._escalate_in_session(session, question, ESCALATED_DEADLINE)
                found = {"status": "person" if question.route == ROUTE_PERSON else "waiting"}
            session.commit()
        return found

    def answer_by_person(self, tenant_id: str, question_id: str, body: str) -> str:
        """Record a person's answer as the question's one reply (idempotent). Returns the reply's id."""
        with self.Session() as session:
            question = self._question(session, tenant_id, question_id)
            if question is None:
                raise ValueError("unknown question")
            rid = reply_id(question.id)
            if session.get(AgentMessageModel, (tenant_id, rid)) is None:
                now = _now()
                session.add(AgentMessageModel(
                    tenant_id=tenant_id, id=rid, child_run_id=question.child_run_id, direction=TO_CHILD,
                    kind="reply", sender_run_id=question.sender_run_id, body=body, state=DELIVERED,
                    reason="person", reply_to=question.id, delivered_run_id=question.sender_run_id, delivered_at=now,
                    created_at=now, updated_at=now,
                ))
            session.commit()
        return rid

    def escalate_orphaned(self, limit: int = 100, tenant_id: str | None = None) -> list[dict[str, Any]]:
        """Send to a person every open question nobody on the parent's side can read any more. Returns the asking
        runs to wake."""
        with self.Session() as session:
            rows = session.execute(_ORPHANED, {"tenant": tenant_id, "limit": limit}).all()
        woken = []
        for found in rows:
            with self.Session() as session:
                question = self._question(session, found.tenant_id, found.id)
                if question is None or question.route != ROUTE_PARENT:
                    continue
                if session.get(AgentMessageModel, (found.tenant_id, reply_id(question.id))) is not None:
                    continue
                self._escalate_in_session(session, question, ESCALATED_PARENT_GONE)
                session.commit()
                woken.append({"tenant_id": found.tenant_id, "run_id": question.sender_run_id})
        return woken

    def waiting_parents(self, limit: int = 100, tenant_id: str | None = None) -> list[dict[str, Any]]:
        """Parent conversations with a question waiting and no turn under way. Each: tenant_id, conversation_id,
        message_id (the oldest waiting)."""
        with self.Session() as session:
            rows = session.execute(_WAITING_PARENTS, {"tenant": tenant_id, "limit": limit}).all()
        return [
            {"tenant_id": r.tenant_id, "conversation_id": r.conversation_id, "message_id": r.message_id}
            for r in rows
        ]

    def wake_parent(
        self, tenant_id: str, conversation_id: str, *, message: str, refusal: str | None,
        roles: Sequence[str] | None, max_turns_per_hour: int,
    ) -> dict[str, Any]:
        """Start a turn of an idle parent conversation with the questions waiting for it (those of the checked
        message's identity). `{outcome: started | escalated | busy | none, wake: [asking runs]}`: a parent that may
        not be woken sends its questions to a person."""
        model = AgentMessageModel
        runs = RunStore(self.engine)
        result: dict[str, Any] = {"outcome": "none", "wake": []}
        with self.Session() as session:
            links = list(session.scalars(
                select(AgentLinkModel)
                .where(AgentLinkModel.tenant_id == tenant_id,
                       AgentLinkModel.parent_conversation_id == str(conversation_id))
                .order_by(AgentLinkModel.child_run_id).with_for_update(skip_locked=True)
            ))
            if not links:
                return result
            waiting = list(session.scalars(
                select(model)
                .where(model.tenant_id == tenant_id, model.child_run_id.in_([x.child_run_id for x in links]),
                       model.direction == TO_PARENT, model.state == QUEUED,
                       or_(model.route.is_(None), model.route == ROUTE_PARENT))
                .order_by(model.seq).with_for_update()
            ))
            first = next((row for row in waiting if row.id == str(message)), None)
            if first is None:
                return result
            sender = self._run(session, tenant_id, first.sender_run_id)
            assert sender is not None
            identity = _identity(sender)
            batch = []
            for row in waiting:
                run = self._run(session, tenant_id, row.sender_run_id)
                if run is not None and _identity(run) == identity:
                    batch.append(row)
            conversation = session.get(ConversationModel, str(conversation_id))
            reason, version = refusal, None
            if conversation is None or conversation.tenant_id != tenant_id:
                reason = ESCALATED_PARENT_GONE
            if reason is None:
                keys = {"a": conversation.agent_id, "t": tenant_id}
                agent = session.execute(
                    text("SELECT archived FROM agents WHERE id = :a AND tenant_id = :t FOR SHARE"), keys
                ).first()
                version = session.execute(
                    text("SELECT max(version) FROM agent_versions WHERE agent_id = :a AND tenant_id = :t"), keys
                ).scalar_one_or_none()
                if agent is None or agent.archived or version is None:
                    reason = ESCALATED_PARENT_GONE
            if reason is None:
                recent = session.scalar(
                    select(func.count(func.distinct(model.delivered_run_id))).where(
                        model.tenant_id == tenant_id, model.child_run_id.in_([x.child_run_id for x in links]),
                        model.direction == TO_PARENT, model.delivered_request.is_(None),
                        model.delivered_at > _now() - timedelta(hours=1),
                    )
                )
                if recent >= max_turns_per_hour:
                    reason = RATE_LIMITED
            if reason is not None:
                for row in batch:
                    self._escalate_in_session(
                        session, row, reason if reason in (ESCALATED_PARENT_GONE, RATE_LIMITED) else ESCALATED_FORBIDDEN
                    )
                    result["wake"].append(row.sender_run_id)
                session.commit()
                return {**result, "outcome": "escalated"}
            turn_id = follow_up_turn_run_id(batch[0].id)
            if session.get(RunModel, turn_id) is not None:  # as in reopen: not a turn this wake-up created
                self._escalate_in_session(session, batch[0], DERIVED_RUN_MISMATCH)
                session.commit()
                return {"outcome": "escalated", "wake": [batch[0].sender_run_id]}
            on_behalf_of, key_id = identity
            try:
                _, created = runs.within(session).create_turn(
                    tenant_id, str(conversation_id), version, follow_up_input([_message(r) for r in batch]),
                    uuid.UUID(turn_id), traceparent=sender.traceparent,
                    actor=RunActor(
                        kind="run", subject=sender.id, on_behalf_of=on_behalf_of,
                        roles=None if on_behalf_of is None else tuple(sorted(roles or ())), key_id=key_id,
                    ),
                )
            except TurnInProgress:
                return {**result, "outcome": "busy"}
            if not created:
                return result
            now = _now()
            for row in batch:
                row.state, row.delivered_run_id, row.delivered_at, row.updated_at = DELIVERED, turn_id, now, now
            audit_in_session(session, AuditEntry(
                tenant_id=tenant_id, actor_kind="service", actor_subject=sender.id, action="agent_message.deliver",
                outcome="success", resource_kind=MESSAGE_RESOURCE, resource_id=batch[0].id, run_id=turn_id,
                detail={"count": len(batch)},
            ))
            session.commit()
            return {**result, "outcome": "started"}

    # ------------------------------------------------------------------------------- notices

    def notify_parents(self, limit: int = 100, tenant_id: str | None = None) -> int:
        """Tell each parent that has no conversation about the ended runs of its children: a notice the running parent
        reads at its next safe point, or an undeliverable one when the parent has ended too. (A parent conversation
        is woken by the child's run subscription instead.) Returns how many were written."""
        with self.Session() as session:  # notices the parent ended without reading
            for notice in list(session.scalars(
                select(AgentMessageModel)
                .join(AgentLinkModel, (AgentLinkModel.tenant_id == AgentMessageModel.tenant_id)
                      & (AgentLinkModel.child_run_id == AgentMessageModel.child_run_id))
                .join(RunModel, (RunModel.tenant_id == AgentLinkModel.tenant_id)
                      & (RunModel.id == AgentLinkModel.parent_run_id))
                .where(AgentMessageModel.kind == "notice", AgentMessageModel.state == QUEUED,
                       RunModel.status.in_(sorted(TERMINAL_RUN_STATUSES)),
                       *(() if tenant_id is None else (AgentMessageModel.tenant_id == tenant_id,)))
                .order_by(AgentMessageModel.seq).limit(limit)
                .with_for_update(of=AgentMessageModel, skip_locked=True)
            )):
                self._give_up(session, notice.tenant_id, [notice], ESCALATED_PARENT_GONE)
            session.commit()
        with self.Session() as session:
            rows = session.execute(_ENDED_UNTOLD, {"tenant": tenant_id, "limit": limit}).all()
        written = 0
        for found in rows:
            with self.Session() as session:
                link = session.scalars(
                    select(AgentLinkModel)
                    .where(AgentLinkModel.tenant_id == found.tenant_id,
                           AgentLinkModel.child_run_id == found.child_run_id)
                    .with_for_update()
                ).first()
                run = self._run(session, found.tenant_id, found.run_id)
                mid = notice_id(found.run_id)
                if link is None or run is None or session.get(AgentMessageModel, (found.tenant_id, mid)) is not None:
                    continue
                parent = self._run(session, found.tenant_id, link.parent_run_id)
                gone = parent is None or parent.status in TERMINAL_RUN_STATUSES
                code = session.execute(
                    text("SELECT data->>'error_code' FROM execution_events"
                         " WHERE tenant_id = :t AND run_id = :r AND event_key = 'end'"),
                    {"t": found.tenant_id, "r": run.id},
                ).scalar_one_or_none()
                status = "cancelled" if code == "run_cancelled" else run.status
                body = child_notice(
                    status=status, output=run.output if status in ("completed", "skipped") else None,
                    error_code=code, error=run.error, unknown=run.status == "needs_attention",
                )
                now = _now()
                session.add(AgentMessageModel(
                    tenant_id=found.tenant_id, id=mid, child_run_id=link.child_run_id, direction=TO_PARENT,
                    kind="notice", sender_run_id=run.id, body=body, state=UNDELIVERABLE if gone else QUEUED,
                    reason=ESCALATED_PARENT_GONE if gone else None, created_at=now, updated_at=now,
                ))
                session.flush()
                append_event_in_session(
                    session, found.tenant_id, run.id, event_key(mid, "undelivered" if gone else "sent"),
                    "agent_message_undelivered" if gone else "agent_message_sent",
                    {"message_id": mid, "reason": ESCALATED_PARENT_GONE} if gone else {
                        "message_id": mid, "kind": "notice", "direction": TO_PARENT,
                        "peer_run_id": link.parent_run_id, "body": body,
                    },
                )
                session.commit()
                written += 1
        return written

    # ------------------------------------------------------------------------------- what people see

    def _names(self, session, tenant_id: str, table: str, ids: set[str]) -> dict[str, str]:
        if not ids:
            return {}
        statement = _AGENT_NAMES if table == "agents" else _WORKFLOW_NAMES
        rows = session.execute(statement, {"t": tenant_id, "ids": sorted(ids)}).all()
        return {row.id: row.name for row in rows}

    def background_children(self, tenant_id: str, parent_run_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """The children a run started in the background, oldest first. Each: what it runs (`kind`, `name`, ids), its
        `task`, the `latest_run_id` of its thread with that run's display `status`, `active_run_id` (that run while
        it has not ended), its latest messages and the open `question` it waits on (None when none)."""
        message_model = AgentMessageModel
        found: list[dict[str, Any]] = []
        with self.Session() as session:
            links = list(session.scalars(
                select(AgentLinkModel)
                .where(AgentLinkModel.tenant_id == tenant_id, AgentLinkModel.parent_run_id == str(parent_run_id))
                .order_by(AgentLinkModel.created_at, AgentLinkModel.child_run_id).limit(limit)
            ))
            agents = self._names(session, tenant_id, "agents", {x.child_agent_id for x in links if x.child_agent_id})
            workflows = self._names(
                session, tenant_id, "workflows", {x.child_workflow_id for x in links if x.child_workflow_id}
            )
            for link in links:
                thread = self._thread(session, link)
                if not thread:
                    continue
                original, latest = thread[0], thread[-1]
                shown = session.execute(
                    _run_select().where(RunModel.tenant_id == tenant_id, RunModel.id == latest.id)
                ).one()
                messages = list(session.scalars(
                    select(message_model)
                    .where(message_model.tenant_id == tenant_id, message_model.child_run_id == link.child_run_id)
                    .order_by(message_model.seq.desc()).limit(MAX_SHOWN_MESSAGES)
                ))[::-1]
                agent = link.child_agent_id
                found.append({
                    "child_run_id": link.child_run_id, "kind": "agent" if agent else "workflow", "agent_id": agent,
                    "workflow_id": link.child_workflow_id,
                    "name": agents.get(agent) if agent else workflows.get(link.child_workflow_id),
                    "task": _clip_task(original.input), "created_at": link.created_at,
                    "latest_run_id": latest.id, "status": _run_dict(*shown)["display_status"],
                    "active_run_id": None if latest.status in TERMINAL_RUN_STATUSES else latest.id,
                    "messages": [_message(row) for row in messages],
                    "question": self._open_question(session, tenant_id, messages),
                })
        return found

    def _open_question(self, session, tenant_id: str, messages: list[AgentMessageModel]) -> dict[str, Any] | None:
        """The newest question among `messages` that has no reply and whose run still waits for one."""
        answered = {row.reply_to for row in messages if row.kind == "reply"}
        for row in reversed(messages):
            if row.kind != "question" or row.id in answered:
                continue
            asking = self._run(session, tenant_id, row.sender_run_id)
            if asking is None or asking.status in TERMINAL_RUN_STATUSES:
                continue
            approval_key = None
            if row.route == ROUTE_PERSON:
                card = next((
                    card for card in session.execute(_ASK_CARDS, {"t": tenant_id, "r": asking.id})
                    if message_id(asking.id, card.approval_key) == row.id
                ), None)
                if card is not None and card.decided:
                    continue  # a person declined it, or nobody answered in time
                approval_key = None if card is None else card.approval_key  # None: the card is about to open
            return {
                "message_id": row.id, "route": row.route, "body": row.body, "run_id": asking.id,
                "approval_key": approval_key, "deadline": row.deadline,
            }
        return None

    def question_context(
        self, tenant_id: str, run_id: str, tool_call_id: str, *, shown_task: Callable[[str], str] | None = None
    ) -> dict[str, Any] | None:
        """Who asks the question of an `ask_parent` card and why a person got it, or None for any other tool call.
        `shown_task` rewrites the child's whole task before it is cut (a caller that gets it masked)."""
        mid = message_id(run_id, tool_call_id)
        with self.Session() as session:
            row = session.get(AgentMessageModel, (tenant_id, mid))
            link = None if row is None else session.get(AgentLinkModel, (tenant_id, row.child_run_id))
            if row is None or row.kind != "question" or link is None:
                return None
            child = self._run(session, tenant_id, link.child_run_id)
            parent = self._run(session, tenant_id, link.parent_run_id)
            parent_agent = None if parent is None else parent.agent_id
            names = self._names(
                session, tenant_id, "agents", {x for x in (link.child_agent_id, parent_agent) if x}
            )
            reason = session.execute(
                _ESCALATION_REASON, {"t": tenant_id, "r": row.sender_run_id, "k": event_key(mid, "escalated")}
            ).scalar_one_or_none()
        task = None if child is None else child.input
        if task is not None and shown_task is not None:
            task = shown_task(task)
        return {
            "message_id": mid, "reason": reason, "task": _clip_task(task),
            "child_run_id": row.sender_run_id, "child_agent_id": link.child_agent_id,
            "child_agent_name": names.get(link.child_agent_id), "parent_run_id": link.parent_run_id,
            "parent_agent_id": parent_agent, "parent_agent_name": names.get(parent_agent),
        }

    # ------------------------------------------------------------------------------- reading

    def history(self, tenant_id: str, run_id: str, limit: int = 200) -> list[dict[str, Any]]:
        """The messages a run sent or received, and those still waiting for it, oldest first."""
        model = AgentMessageModel
        run_id = str(run_id)
        statement = (
            select(model)
            .where(
                model.tenant_id == tenant_id,
                or_(
                    model.sender_run_id == run_id,
                    model.delivered_run_id == run_id,
                    (model.child_run_id == run_id) & (model.direction == TO_CHILD) & (model.state != DELIVERED),
                ),
            )
            .order_by(model.seq)
            .limit(limit)
        )
        with self.Session() as session:
            return [_message(row) for row in session.scalars(statement)]


_AGENT_NAMES = text("SELECT id, name FROM agents WHERE tenant_id = :t AND id = ANY(:ids)")
_WORKFLOW_NAMES = text("SELECT id, name FROM workflows WHERE tenant_id = :t AND id = ANY(:ids)")
_ASK_CARDS = text(
    "SELECT approval_key, decided_at IS NOT NULL AS decided FROM pending_approvals"
    " WHERE tenant_id = :t AND run_id = :r AND kind = 'tool' AND tool_name = 'ask_parent'"
)
_ESCALATION_REASON = text(
    "SELECT data->>'reason' FROM execution_events WHERE tenant_id = :t AND run_id = :r AND event_key = :k"
)

# Child threads (their original run, and the turns of their conversation) where every run has ended, with a message
# waiting.
_WAITING = text(
    """
    SELECT m.tenant_id, m.child_run_id, (array_agg(m.id ORDER BY m.seq))[1] AS message_id
    FROM agent_messages m
    JOIN agent_links l ON l.tenant_id = m.tenant_id AND l.child_run_id = m.child_run_id
    WHERE m.state = 'queued' AND m.direction = 'to_child' AND m.kind = 'send'
      AND (CAST(:tenant AS text) IS NULL OR m.tenant_id = :tenant)
      AND NOT EXISTS (
          SELECT 1 FROM runs r
          WHERE r.tenant_id = l.tenant_id AND r.id = l.child_run_id
            AND r.status NOT IN ('completed', 'failed', 'needs_attention', 'skipped'))
      AND NOT EXISTS (
          SELECT 1 FROM runs r
          WHERE r.tenant_id = l.tenant_id AND r.conversation_id = l.child_conversation_id
            AND r.status NOT IN ('completed', 'failed', 'needs_attention', 'skipped'))
    GROUP BY m.tenant_id, m.child_run_id
    ORDER BY min(m.seq)
    LIMIT :limit
    """
)
# Open questions for a parent that is gone: it has no conversation and its run ended, or the conversation was deleted.
_ORPHANED = text(
    """
    SELECT m.tenant_id, m.id
    FROM agent_messages m
    JOIN agent_links l ON l.tenant_id = m.tenant_id AND l.child_run_id = m.child_run_id
    WHERE m.kind = 'question' AND m.route = 'parent' AND (CAST(:tenant AS text) IS NULL OR m.tenant_id = :tenant)
      AND NOT EXISTS (SELECT 1 FROM agent_messages a WHERE a.tenant_id = m.tenant_id AND a.reply_to = m.id)
      AND EXISTS (SELECT 1 FROM runs r WHERE r.tenant_id = m.tenant_id AND r.id = m.sender_run_id
                  AND r.status NOT IN ('completed', 'failed', 'needs_attention', 'skipped'))
      AND CASE WHEN l.parent_conversation_id IS NULL
               THEN NOT EXISTS (SELECT 1 FROM runs p WHERE p.tenant_id = l.tenant_id AND p.id = l.parent_run_id
                                AND p.status NOT IN ('completed', 'failed', 'needs_attention', 'skipped'))
               ELSE NOT EXISTS (SELECT 1 FROM conversations c WHERE c.tenant_id = l.tenant_id
                                AND c.id = l.parent_conversation_id)
          END
    ORDER BY m.seq
    LIMIT :limit
    """
)
_WAITING_PARENTS = text(
    """
    SELECT m.tenant_id, l.parent_conversation_id AS conversation_id,
           (array_agg(m.id ORDER BY m.seq))[1] AS message_id
    FROM agent_messages m
    JOIN agent_links l ON l.tenant_id = m.tenant_id AND l.child_run_id = m.child_run_id
    WHERE m.state = 'queued' AND m.direction = 'to_parent' AND (m.route IS NULL OR m.route = 'parent')
      AND l.parent_conversation_id IS NOT NULL
      AND (CAST(:tenant AS text) IS NULL OR m.tenant_id = :tenant)
      AND NOT EXISTS (
          SELECT 1 FROM runs r
          WHERE r.tenant_id = l.tenant_id AND r.conversation_id = l.parent_conversation_id
            AND r.status NOT IN ('completed', 'failed', 'needs_attention', 'skipped'))
    GROUP BY m.tenant_id, l.parent_conversation_id
    ORDER BY min(m.seq)
    LIMIT :limit
    """
)
# Ended runs of the child threads of parents without a conversation that no notice tells of yet: the child itself and
# the turns messages started (a person's own turn in a child conversation is not the parent's business).
_ENDED_UNTOLD = text(
    """
    SELECT l.tenant_id, l.child_run_id, r.id AS run_id
    FROM agent_links l
    JOIN runs r ON r.tenant_id = l.tenant_id AND (
        r.id = l.child_run_id OR r.id IN (
            SELECT m.delivered_run_id FROM agent_messages m
            WHERE m.tenant_id = l.tenant_id AND m.child_run_id = l.child_run_id AND m.kind = 'send'
              AND m.delivered_request IS NULL AND m.delivered_run_id IS NOT NULL))
    WHERE l.parent_conversation_id IS NULL AND (CAST(:tenant AS text) IS NULL OR l.tenant_id = :tenant)
      AND r.status IN ('completed', 'failed', 'needs_attention', 'skipped') AND r.updated_at > now() - interval '1 day'
      AND EXISTS (SELECT 1 FROM execution_events e WHERE e.tenant_id = r.tenant_id AND e.run_id = r.id
                  AND e.event_key = 'end')
      AND NOT EXISTS (SELECT 1 FROM agent_messages n WHERE n.tenant_id = r.tenant_id AND n.sender_run_id = r.id
                      AND n.kind = 'notice')
    ORDER BY r.updated_at, r.id
    LIMIT :limit
    """
)
_UNSTARTED = text(
    """
    SELECT r.id AS run_id, r.tenant_id, r.agent_id, r.agent_version AS version, v.spec, r.input
    FROM runs r
    JOIN agent_versions v ON v.tenant_id = r.tenant_id AND v.agent_id = r.agent_id AND v.version = r.agent_version
    WHERE r.status = 'queued' AND r.created_at > :newer_than
      AND (CAST(:tenant AS text) IS NULL OR r.tenant_id = :tenant)
      AND EXISTS (SELECT 1 FROM agent_messages m
                  WHERE m.tenant_id = r.tenant_id AND m.delivered_run_id = r.id AND m.delivered_request IS NULL
                    AND m.kind <> 'reply')
    ORDER BY r.created_at, r.id
    LIMIT :limit
    """
)


__all__ = [
    "DELIVERED",
    "QUEUED",
    "TO_CHILD",
    "TO_PARENT",
    "UNDELIVERABLE",
    "AgentLinkModel",
    "AgentMessageModel",
    "AgentMessageStore",
    "link_child_in_session",
]
