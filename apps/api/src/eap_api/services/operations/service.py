"""Operation cards for an agent run (`operations__find` and `operations__propose`; design: "Studio operations as cards").

The business logic behind routes/agent_operations.py. The caller is a live agent run with the `operations.propose`
capability (a run token the identity plug-in verified). `assess` is the whole of proposing: it checks who the run acts
for, validates the operation and its arguments, reads the facts through the services with the proposer's rights and
stores a card (`OperationProposalStore`). Nothing changes here: the change is made later, in the approver's own request
(`OperationExecutor`), and the run then reads only a minimal result.

A call that cannot succeed is stored as a `refused` proposal with its code and message, and answered as such: the worker
raises no card and the tool body returns the same refusal, so a replay is deterministic and there is a trace without an
inbox item. A refusal that is a `Forbidden` also leaves an audit row naming the run.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from eap_iam import Principal, acting_key
from eap_run_store import AgentSupervisionStore, AuditEntry, AuditStore
from eap_run_store.definition_errors import DefinitionError
from eap_run_store.operations import NewProposal, OperationProposalStore, Proposal
from eap_schemas.approvals import DEFAULT_APPROVAL_TIMEOUT_HOURS
from eap_schemas.operations import (
    MAX_OPEN_PER_CONVERSATION,
    MAX_PER_RUN,
    MAX_PROPOSE_ARGS_BYTES,
    MAX_WHY_CHARS,
    OPERATIONS_TOOL_ID,
    Card,
    RequestedBy,
    card_hash,
    one_line,
    plain_text,
)

from eap_api.services.access import Access
from eap_api.services.agent_run_access import RunCall, acting_user_id, resolve_run_call
from eap_api.services.authz import AuthzService
from eap_api.services.errors import Forbidden, InvalidInput, ServiceError
from eap_api.services.operations.card import build_card
from eap_api.services.operations.registry import (
    OPERATIONS,
    NeedsStudio,
    Operation,
    OperationContext,
    Registry,
    Services,
)
from eap_api.services.publish_agents import content_hash
from eap_api.text_checks import unstorable_strings

MAX_QUERY_CHARS = 200
SELF_TARGET = "self_target"
NOT_THE_PROPOSERS_RIGHT = "The person this Bot acts for may not do this themselves."


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FindArgs(_Args):
    query: str | None = Field(default=None, max_length=MAX_QUERY_CHARS)


class ProposeArgs(_Args):
    operation: str = Field(min_length=1, max_length=100)
    args: dict[str, Any] = Field(default_factory=dict)
    why: str = Field(min_length=1, max_length=MAX_WHY_CHARS)


class _Refused(Exception):
    """A proposal that cannot become a card: stored, and answered, as a refusal."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _problems(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or 'args'}: {e['msg']}"
        for e in exc.errors(include_input=False, include_url=False)[:6]
    )


def _allowed(spec: dict[str, Any]) -> list[str] | None:
    """The agent spec's `operations.allow`, or None for the default offer (tiers 1 and 2)."""
    section = spec.get("operations")
    allow = section.get("allow") if isinstance(section, dict) else None
    return [a for a in allow if isinstance(a, str)] if isinstance(allow, list) else None


def offers(spec: dict[str, Any] | None, operation: str) -> bool:
    """Whether a run of this agent spec may propose `operation`: the spec lists `operations.propose` and its
    `operations.allow` (or the default offer) includes the operation."""
    if not isinstance(spec, dict) or OPERATIONS_TOOL_ID not in (spec.get("tools") or ()):
        return False
    return any(info.id == operation for info in OPERATIONS.find(None, _allowed(spec)))


def _timeout_hours(spec: dict[str, Any]) -> int:
    approvals = spec.get("approvals")
    hours = approvals.get("timeout_hours") if isinstance(approvals, dict) else None
    return hours if isinstance(hours, int) and hours > 0 else DEFAULT_APPROVAL_TIMEOUT_HOURS


class OperationService:
    def __init__(
        self, session: Session, authz: AuthzService, store: AgentSupervisionStore, proposals: OperationProposalStore,
        audit: AuditStore, services_factory: Callable[[Access], Services], registry: Registry | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = session
        self._authz = authz
        self._store = store
        self._proposals = proposals
        self._audit = audit
        self._services = services_factory
        self._registry = registry or OPERATIONS
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------------------------- entry points

    def find(self, caller: Principal, run_id: str, args: dict[str, Any]) -> dict[str, Any]:
        """The operations this run may propose, each with its argument schema."""
        parsed = self._parse(FindArgs, args)
        call = resolve_run_call(self._authz, self._store, caller, run_id, None, write=False)
        found = self._registry.find(parsed.query, _allowed(call.run.spec))
        return {"operations": [
            {"id": i.id, "tier": i.tier, "summary": i.summary, "args_schema": i.args_schema} for i in found
        ]}

    def assess(self, caller: Principal, run_id: str, args: dict[str, Any], tool_call_id: str | None) -> dict[str, Any]:
        """Write and store the card of one proposal (or the refusal), once per tool call."""
        if not tool_call_id:
            raise InvalidInput("assess needs the tool call id", code="invalid_tool_call_id")
        operation_name = args.get("operation") if isinstance(args.get("operation"), str) else None
        try:
            call = resolve_run_call(self._authz, self._store, caller, run_id, tool_call_id, write=True)
        except Forbidden as exc:
            self._audit_denied(caller, run_id, operation_name, None, exc.code)
            raise
        existing = self._proposals.get(call.tenant, call.run.run_id, tool_call_id)
        if existing is not None:  # a replayed call: what was first answered stands
            return self._answer(existing)
        now = self._clock()
        try:
            op, parsed, why = self._validated(call, args)
            self._check_limits(call, op, parsed, now)
            ctx = self._context(call)
            card = self._card(call, op, ctx, parsed, why, now)
            subject = content_hash(op.subject(ctx, parsed))
        except _Refused as refusal:
            return self._answer(self._refuse(call, args, operation_name, refusal.code, refusal.message, now))
        except NeedsStudio as exc:
            link = f" ({exc.link})" if exc.link else ""
            return self._answer(self._refuse(call, args, operation_name, "needs_studio", f"{exc.message}{link}", now))
        except (ServiceError, DefinitionError) as exc:
            code = str(getattr(exc, "code", None) or f"http_{getattr(exc, 'status_code', 'error')}")
            message = exc.message if isinstance(exc, ServiceError) else str(exc.detail)
            if isinstance(exc, Forbidden):
                self._audit_denied(caller, run_id, operation_name, None, code)
            return self._answer(self._refuse(call, args, operation_name, code, one_line(message, 500), now))
        stored = self._proposals.record(NewProposal(
            tenant_id=call.tenant, run_id=call.run.run_id, tool_call_id=tool_call_id,
            conversation_id=call.run.conversation_id, agent_id=call.run.agent_id, acts_for=acting_user_id(call.principal),
            operation=op.id, args=parsed.model_dump(mode="json"), args_hash=self._args_hash(op.id, parsed),
            subject_hash=subject, card=card.model_dump(mode="json"), card_hash=card_hash(card),
            summary=plain_text(card), tier=card.tier, status="open", code=None, message=None, created_at=now,
            expires_at=card.expires_at,
        ))
        return self._answer(stored)

    def result(self, caller: Principal, run_id: str, tool_call_id: str | None) -> dict[str, Any]:
        """The minimal result of a proposal: status, code, a platform message, ids. Never an object or a value."""
        if not tool_call_id:
            raise InvalidInput("result needs the tool call id", code="invalid_tool_call_id")
        call = resolve_run_call(self._authz, self._store, caller, run_id, tool_call_id, write=False)
        found = self._proposals.read_result(call.tenant, call.run.run_id, tool_call_id, self._clock())
        return found.model_dump(mode="json")

    # ------------------------------------------------------------------------------------- checks

    @staticmethod
    def _parse(model: type[_Args], args: dict[str, Any]) -> Any:
        if unstorable_strings(args):
            raise InvalidInput("an argument holds a character the database cannot store", code="invalid_arguments")
        try:
            return model.model_validate(args)
        except ValidationError as exc:
            raise InvalidInput(_problems(exc), code="invalid_arguments") from None

    def _validated(self, call: RunCall, raw: dict[str, Any]) -> tuple[Operation, BaseModel, str]:
        if len(json.dumps(raw, default=str)) > MAX_PROPOSE_ARGS_BYTES:
            raise _Refused("invalid_arguments", "the arguments are too large")
        if unstorable_strings(raw):
            raise _Refused("invalid_arguments", "an argument holds a character the database cannot store")
        try:
            outer = ProposeArgs.model_validate(raw)
        except ValidationError as exc:
            raise _Refused("invalid_arguments", _problems(exc)) from None
        offered = {i.id for i in self._registry.find(None, _allowed(call.run.spec))}
        op = self._registry.get(outer.operation)
        if op is None or op.id not in offered:
            raise _Refused("unknown_operation", "there is no such operation; call operations__find to list them")
        try:
            parsed = op.args.model_validate(outer.args)
        except ValidationError as exc:
            raise _Refused("invalid_arguments", _problems(exc)) from None
        if str(getattr(parsed, "agent_id", "")) == call.run.agent_id:
            raise _Refused(SELF_TARGET, "a Bot does not propose changes to its own definition")
        return op, parsed, outer.why

    def _check_limits(self, call: RunCall, op: Operation, parsed: BaseModel, now: datetime) -> None:
        counts = self._proposals.open_counts(call.tenant, call.run.run_id, call.run.conversation_id, now)
        if counts.open_in_conversation >= MAX_OPEN_PER_CONVERSATION:
            raise _Refused(
                "too_many_open_proposals",
                f"this conversation already has {MAX_OPEN_PER_CONVERSATION} proposals waiting for a decision",
            )
        if counts.in_run >= MAX_PER_RUN:
            raise _Refused("run_proposal_limit", f"a run proposes at most {MAX_PER_RUN} changes")
        if self._proposals.denied_before(call.tenant, call.run.conversation_id, op.id, self._args_hash(op.id, parsed)):
            raise _Refused("denied_before", "a person denied this change in this conversation; do not propose it again")

    def _context(self, call: RunCall) -> OperationContext:
        return OperationContext(
            access=call.access, tenant_id=call.tenant, services=self._services(call.access), run_id=call.run.run_id,
            agent_id=call.run.agent_id,
        )

    def _card(
        self, call: RunCall, op: Operation, ctx: OperationContext, parsed: BaseModel, why: str, now: datetime
    ) -> Card:
        by = RequestedBy(
            agent_id=call.run.agent_id, agent_name=str(call.run.spec.get("name") or call.run.agent_id),
            conversation_id=call.run.conversation_id, run_id=call.run.run_id, subject=acting_user_id(call.principal),
        )
        card = build_card(op, ctx, parsed, requested_by=by, why=why, now=now, timeout_hours=_timeout_hours(call.run.spec))
        if card.target.kind == "agent" and card.target.id == call.run.agent_id:
            raise _Refused(SELF_TARGET, "a Bot does not propose changes to its own definition")
        try:  # the right is the approver's, checked again then; the proposer without it still gets a card that says so
            op.authorize(ctx, parsed)
        except Forbidden:
            card = card.model_copy(update={"warnings": (*card.warnings, NOT_THE_PROPOSERS_RIGHT)})
        return card

    @staticmethod
    def _args_hash(operation: str, parsed: BaseModel) -> str:
        return content_hash({"operation": operation, "args": parsed.model_dump(mode="json")})

    # ------------------------------------------------------------------------------------- the rows

    def _refuse(
        self, call: RunCall, raw: dict[str, Any], operation: str | None, code: str, message: str, now: datetime
    ) -> Proposal:
        """Store the refusal. It keeps the hash of what was asked, never the arguments themselves."""
        known = self._registry.get(operation) if operation else None
        return self._proposals.record(NewProposal(
            tenant_id=call.tenant, run_id=call.run.run_id, tool_call_id=call.tool_call_id or "",
            conversation_id=call.run.conversation_id, agent_id=call.run.agent_id, acts_for=acting_user_id(call.principal),
            operation=(operation or "unknown")[:100], args={}, args_hash=content_hash(raw), subject_hash=None, card=None,
            card_hash=None, summary=None, tier=known.tier if known else 2, status="refused", code=code[:100],
            message=one_line(message, 1000), created_at=now, expires_at=now,
        ))

    @staticmethod
    def _answer(row: Proposal) -> dict[str, Any]:
        if row.status == "refused":
            return {"status": "refused", "code": row.code, "message": row.message}
        # `expires_at` is when the card stops being answerable (ISO, UTC): the run's wait ends no later than that.
        expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
        return {
            "status": "card", "card_hash": row.card_hash, "summary": row.summary, "proposal_id": str(row.id),
            "expires_at": expires.astimezone(timezone.utc).isoformat(),
        }

    def _audit_denied(
        self, caller: Principal, run_id: str, operation: str | None, target: tuple[str, str] | None, reason: str | None
    ) -> None:
        detail: dict[str, Any] = {"name": f"agent_run:{run_id}"}
        if reason:
            detail["reason"] = reason
        key = acting_key(caller)
        if key is not None:
            detail["via_api_key"] = key
        self._db.rollback()  # the audit store takes its own connection: hold none of this one while it does
        self._audit.record(AuditEntry(
            tenant_id=caller.tenant_id, actor_kind="run", actor_subject=caller.subject, on_behalf_of=caller.on_behalf_of,
            action=f"operation.{operation or 'propose'}"[:100], outcome="denied", run_id=run_id,
            resource_kind=target[0] if target else None, resource_id=target[1] if target else None, detail=detail,
        ))


__all__ = ["FindArgs", "OperationService", "ProposeArgs"]
