"""Approving an operation card, and carrying it out (design: "Studio operations as cards", 4.4 and 4.5).

`ApprovalService` calls this for a tool call that has a stored proposal. The rules run in the approver's own request
and in the spec's order, after rule 1 (a person, with `approve` on the Bot's agent), which the approval service has
already checked. A refusal writes nothing, except that rule 6 closes the proposal as stale:

    2  the card's hash equals the stored one (a client that never rendered the card cannot approve it)
    4  an operation that is `self_only` is approved by the person the run acts for
    5  the operation's own right on the target, with the approver's `Access`, and the right to approve what the card grants
    6  what the card depends on (`subject`), computed now, equals what it was when the card was written

Phase 2 adds the two rules that need a tier 3 entry and an entry with input fields:

    3  a tier 3 card is approved by an interactive person (`eap_iam.interactive_person`: a user whose sign-in declares it,
       never a key, a grant token, a run or a webhook) who is the person the run acts for, within the card's hour. It
       runs first: before the hash and the subject, so a caller that is not that person learns nothing about the card
    7  the inputs the approver sent match the card's input fields (`validate_inputs`); a card with input fields is
       approved only by a caller that can draw them (`inputs_accepted`: the REST approve route), else 409
       `approve_in_studio`

An input value reaches `execute` as `InputValues` and goes nowhere else: no refusal, stored message, audit row or log
line repeats it (`InputValues.scrub` covers what a service echoes).

The claim happens in the decision's own transaction (`claim_hook`, one claim wins), the change is made once by the entry
(`execute`, as the approver, with the approver's `Access`), and the proposal then records what became of it. A crash
between the claim and the result leaves `claimed`, which a reader turns into `outcome_unknown` after the lease: nothing
runs it again.

This is the one module that calls an entry's `execute` (`test_architecture_operations.py`).
"""

from __future__ import annotations

import dataclasses
import hmac
import logging
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from eap_iam import Principal, interactive_person, key_owner
from eap_run_store import AuditEntry, AuditStore
from eap_run_store.definition_errors import DefinitionError, refuse
from eap_run_store.operations import DENIED_MESSAGE, OperationProposalStore, Proposal
from eap_schemas import settings as platform_settings
from eap_schemas.operations import MAX_TEXT_INPUT_CHARS, Card, InputField, one_line, plain_text

from eap_api.services.access import Access
from eap_api.services.agent_grants import PublishGrants
from eap_api.services.errors import Forbidden, NotFound, ServiceError
from eap_api.services.masking import mask_value
from eap_api.services.operations.inputs import MIN_SCRUBBED_CHARS, NO_INPUTS, InputValues
from eap_api.services.operations.registry import OPERATIONS, Operation, OperationContext, Outcome, Registry, Services
from eap_api.services.publish_agents import content_hash
from eap_api.studio_links import APPROVAL, StudioRef, canonical_path

log = logging.getLogger("eap_api.operations")

CARD_REQUIRED = "card_required"
CARD_NOT_OPEN = "card_not_open"
CHANGED_SINCE_CARD = "changed_since_card"
SELF_ONLY_REQUIRED = "self_only_needs_the_person"
TIER3_NEEDS_PERSON = "tier3_needs_person"
APPROVE_IN_STUDIO = "approve_in_studio"
INPUT_REQUIRED = "input_required"
INPUT_UNKNOWN = "input_unknown"
INPUT_INVALID = "input_invalid"
GRANT_APPROVAL_REQUIRED = "grant_approval_required"
UNKNOWN_OPERATION = "unknown_operation"
INTERNAL_ERROR = "internal_error"
MAX_MESSAGE_CHARS = 500
INTERNAL_MESSAGE = "The change could not be made."
STALE_MESSAGE = (
    "What the card showed changed before it was approved, so nothing was changed. "
    "Propose it again if it is still wanted."
)


class ChangedSinceCard(Exception):
    """Rule 6: the operation's subject is not what it was when the card was written. The proposal is to be closed `stale`
    with a system denial, and the approval answered 409 `changed_since_card` (`message`: what the Bot reads)."""

    def __init__(self, message: str = STALE_MESSAGE) -> None:
        super().__init__(message)
        self.message = message


class CardNotOpen(Exception):
    """The claim found the proposal not open (decided, closed or past its deadline): the decision is not recorded."""


@dataclass(frozen=True)
class Checked:
    """A proposal that passed the approval rules: what `claim_hook` claims and `execute` carries out."""

    proposal: Proposal
    op: Operation
    args: BaseModel
    ctx: OperationContext
    card: Card
    approver: str
    # What the approver typed or picked: handed to `execute`, then dropped. Hidden from `repr` and never stored.
    inputs: InputValues = dataclasses.field(default_factory=InputValues, repr=False, compare=False)


def approval_link(run_id: str, tool_call_id: str) -> str:
    """Where a person decides this approval in Studio (absolute when `EAP_STUDIO_URL` is set)."""
    base = (platform_settings.get("EAP_STUDIO_URL") or "").rstrip("/")
    return f"{base}{canonical_path(StudioRef(APPROVAL, str(run_id), approval_key=tool_call_id))}"


def _actor(access: Access) -> tuple[str, str, str | None]:
    """(actor kind, subject, the key it came through): a personal key's owner is the actor, as in the decision's own row."""
    principal = access.principal
    if principal.kind == "api_key" and key_owner(principal) is not None:
        return "user", str(key_owner(principal)), principal.subject
    return principal.kind, principal.subject, None


def _bounded(text: Any) -> str:
    return one_line(str(mask_value({"message": str(text)})["message"]), MAX_MESSAGE_CHARS)


def require_interactive_person(principal: Principal | None, link: str) -> None:
    """A tier 3 change is approved by an interactive person; `link` is where one decides it. Shared with the approval of
    the Architect's own calls that make such a change (`services.approvals`). None: no caller to check is no person."""
    if principal is None or not interactive_person(principal):
        raise Forbidden(
            "A change of this kind is approved by a person signed in to Studio or the Bot app, not by a key or "
            f"a token. Open it in Studio: {link}", code=TIER3_NEEDS_PERSON)


@dataclass(frozen=True)
class CardView:
    """What an inbox item of an operation call shows: the stored card (with, for this viewer, whether they may approve what
    it grants), its hash, and the words that say all of it."""

    card: dict[str, Any]
    card_hash: str
    summary: str


NO_GRANT_ANSWER_MESSAGE = "This card grants access and its operation cannot say who may approve that, so an admin must."


class OperationExecutor:
    def __init__(
        self, proposals: OperationProposalStore, services_factory: Callable[[Access], Services] | None,
        audit: AuditStore, registry: Registry | None = None, clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._proposals = proposals
        self._services = services_factory
        self._audit = audit
        self._registry = registry or OPERATIONS
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    # ------------------------------------------------------------------------------------- reading

    def has_proposal(self, tenant_id: str, run_id: str, tool_call_id: str) -> bool:
        return self._proposals.get(tenant_id, str(run_id), tool_call_id) is not None

    def views(
        self, tenant_id: str, access: Access | None, keys: Sequence[tuple[str, str]]
    ) -> dict[tuple[str, str], CardView]:
        """The card of each (run id, tool call id) that has a proposal with one; a call with none is left out. The hash and
        the words are the stored ones. `grants.can_approve` and `grants.message` are added for this viewer (decision P7)
        while the proposal is open: they are no part of the card the hash covers."""
        out: dict[tuple[str, str], CardView] = {}
        for key, p in self._proposals.get_many(tenant_id, [(str(r), c) for r, c in keys]).items():
            if p.card is None or p.card_hash is None:
                continue
            card = p.card
            if p.status == "open" and access is not None and isinstance(card.get("grants"), dict) and card["grants"]:
                card = {**card, "grants": {**card["grants"], **self._viewer_grants(p, access)}}
            out[key] = CardView(card, p.card_hash, p.summary or plain_text(Card.model_validate(p.card)))
        return out

    def _viewer_grants(self, p: Proposal, access: Access) -> dict[str, Any]:
        """`{can_approve, message}` for this viewer, from what the entry says approving would grant with their `Access`."""
        op = self._registry.get(p.operation)
        plans = getattr(op, "grant_plans", None)
        if op is None or plans is None or self._services is None:
            return {"can_approve": False, "message": NO_GRANT_ANSWER_MESSAGE}
        try:
            ctx = OperationContext(
                access=access, tenant_id=p.tenant_id, services=self._services(access), run_id=p.run_id,
                agent_id=p.agent_id)
            found = [plan for plan in plans(ctx, op.args.model_validate(p.args)) if plan]
        except (ValidationError, ServiceError, DefinitionError):
            return {"can_approve": False, "message": NO_GRANT_ANSWER_MESSAGE}
        if not found:
            return {"can_approve": True, "message": None}
        line = PublishGrants.card(found)
        return {"can_approve": line["can_approve"], "message": line["message"]}

    # ------------------------------------------------------------------------------------- the rules

    def check(
        self, tenant_id: str, access: Access, run_id: str, tool_call_id: str, card_hash: str | None, user_id: str | None,
        inputs: InputValues | None = None, inputs_accepted: bool = False,
    ) -> Checked | None:
        """None when the call has no proposal (every existing card is untouched); else the proposal after rules 3, 2, 4,
        5, 6 and 7, or the refusal. Nothing is written here. `inputs` are what the approver typed on the card's fields;
        `inputs_accepted` says the caller can draw them (the REST approve route)."""
        proposal = self._proposals.get(tenant_id, str(run_id), tool_call_id)
        if proposal is None:
            return None
        if proposal.status != "open" or proposal.card is None or proposal.card_hash is None:
            raise refuse(409, "This card is no longer open.", code=CARD_NOT_OPEN)
        try:
            card = Card.model_validate(proposal.card)
        except ValidationError:
            raise refuse(409, "This card cannot be read any more.", code=UNKNOWN_OPERATION) from None
        approver = str(user_id or access.principal.subject)
        link = approval_link(str(run_id), tool_call_id)
        # Rule 3: a tier 3 card is for the interactive person the run acts for. First, so nobody else learns more.
        if card.tier == 3:
            require_interactive_person(access.principal, link)
            if approver != proposal.acts_for:
                raise Forbidden(
                    f"Only the person this Bot acts for may approve this. Open it in Studio: {link}", code=TIER3_NEEDS_PERSON)
        # Rule 2: the hash the approver was shown.
        if not card_hash or not hmac.compare_digest(card_hash.encode(), proposal.card_hash.encode()):
            raise refuse(409, "Approve this card with the hash of the card that was shown.", code=CARD_REQUIRED)
        # A card that asks for input is approved by a caller that can draw its fields (never over MCP or AG-UI).
        if card.inputs and not inputs_accepted:
            raise refuse(409, f"This card asks for input. Approve it in Studio or the Bot app: {link}",
                         code=APPROVE_IN_STUDIO, studio_url=link)
        op = self._registry.get(proposal.operation)
        if op is None or self._services is None:
            raise refuse(409, "This operation cannot be approved here.", code=UNKNOWN_OPERATION)
        try:
            args = op.args.model_validate(proposal.args)
        except ValidationError:
            raise refuse(409, "This card cannot be read any more.", code=UNKNOWN_OPERATION) from None
        ctx = OperationContext(
            access=access, tenant_id=tenant_id, services=self._services(access), run_id=str(run_id),
            agent_id=proposal.agent_id)
        # Rule 4: the person the run acts for.
        if op.self_only and approver != proposal.acts_for:
            raise Forbidden("Only the person this Bot acts for may approve this.", code=SELF_ONLY_REQUIRED)
        # Rule 5: the approver's own right on the target, and on what the card grants.
        op.authorize(ctx, args)
        self._require_grants_approvable(op, ctx, args, card)
        # Rule 6: what the card depends on is what it was.
        try:
            shown = op.subject(ctx, args)
            subject = content_hash(shown)
        except (NotFound, DefinitionError) as exc:
            if isinstance(exc, DefinitionError) and exc.status_code != 404:
                raise
            raise ChangedSinceCard() from None
        if proposal.subject_hash is None or not hmac.compare_digest(subject.encode(), proposal.subject_hash.encode()):
            raise ChangedSinceCard()
        # Rule 7: the inputs are the card's.
        values = self._validate_inputs(op, dataclasses.replace(ctx, subject=shown), card, inputs or NO_INPUTS)
        return Checked(proposal, op, args, dataclasses.replace(ctx, subject=shown), card, approver, values)

    @staticmethod
    def _validate_inputs(op: Operation, ctx: OperationContext, card: Card, inputs: InputValues) -> InputValues:
        """Rule 7. Every input the card asks for is present and fits its field, and nothing else is sent. A refusal names the
        field (a name the card itself gave) and the reason, never a value."""
        declared = {field.name: field for field in card.inputs}
        if any(name not in declared for name in inputs):
            raise refuse(422, "An input was sent that the card does not ask for.", code=INPUT_UNKNOWN)
        kept: dict[str, str] = {}
        for field in card.inputs:
            value = inputs.get(field.name)
            if value is None or value == "" and not field.required:
                if field.required:
                    raise refuse(422, f"The card asks for '{field.name}'.", code=INPUT_REQUIRED, field=field.name)
                continue
            reason = _input_problem(op, ctx, card, field, value)
            if reason is not None:
                raise refuse(422, f"The input '{field.name}' is not valid: {reason}.", code=INPUT_INVALID, field=field.name)
            kept[field.name] = value
        return InputValues(kept)

    @staticmethod
    def _require_grants_approvable(op: Operation, ctx: OperationContext, args: BaseModel, card: Card) -> None:
        """A card that grants access is approved by someone who may grant it (an admin): the entry says what it would
        grant with the approver's `Access` (`grant_plans`), and a card with grants and no such answer is refused."""
        if not card.grants:
            return
        plans = getattr(op, "grant_plans", None)
        if plans is None:
            raise Forbidden(
                "This card grants access and its operation cannot say who may approve that, so an admin must.",
                code=GRANT_APPROVAL_REQUIRED,
            )
        grants = ctx.services.grants()
        for plan in plans(ctx, args):
            grants.require_approvable(plan)

    # ------------------------------------------------------------------------------------- the decision's transaction

    def claim_hook(self, checked: Checked, user_id: str | None) -> Callable[[Session], None]:
        """Claim the proposal in the decision's transaction: one approval wins, and a proposal no longer open (closed, or
        past its deadline) refuses the decision with nothing recorded."""
        p = checked.proposal

        def claim(session: Session) -> None:
            if not self._proposals.claim(session, p.tenant_id, p.run_id, p.tool_call_id, checked.approver, self._clock()):
                raise CardNotOpen()

        return claim

    def close_hook(
        self, tenant_id: str, run_id: str, tool_call_id: str, status: Literal["denied", "stale"], message: str | None,
    ) -> Callable[[Session], None]:
        """Close the call's proposal in the decision's transaction (nothing when the call has none, or it is not open)."""
        default = DENIED_MESSAGE if status == "denied" else STALE_MESSAGE
        text = _bounded(message) if message else default

        def close(session: Session) -> None:
            self._proposals.close(session, tenant_id, str(run_id), tool_call_id, status, text, self._clock())

        return close

    # ------------------------------------------------------------------------------------- the change

    def execute(self, checked: Checked, user_id: str | None) -> Outcome:
        """Make the change once, as the approver, and record what became of it. An ordinary failure is a `failed`
        outcome with the service's code and a bounded message (never a response body); it is not retried."""
        op, ctx, p = checked.op, checked.ctx, checked.proposal
        try:
            outcome = op.execute(ctx, checked.approver, checked.args, checked.inputs)
            if outcome.message:  # a service may echo what it was given
                outcome = dataclasses.replace(outcome, message=checked.inputs.scrub(outcome.message))
        except ServiceError as exc:
            outcome = Outcome("failed", exc.code, _bounded(checked.inputs.scrub(exc.message)))
        except DefinitionError as exc:
            outcome = Outcome("failed", exc.code or f"http_{exc.status_code}", _bounded(checked.inputs.scrub(exc.detail)))
        except Exception as exc:  # noqa: BLE001 - never raised into the approver's request; the proposal records it
            log.error("operation %s failed (%s)", op.id, type(exc).__name__)
            outcome = Outcome("failed", INTERNAL_ERROR, INTERNAL_MESSAGE)
        recorded = self._proposals.finish(
            p.tenant_id, p.run_id, p.tool_call_id, outcome.status, outcome.code,
            _bounded(outcome.message) if outcome.message else None, dict(outcome.ids), self._clock(),
        )
        if not recorded:
            log.warning("operation %s: the proposal %s was no longer claimed when its result came", op.id, p.id)
        self._audit_outcome(checked, outcome)
        return outcome

    def _audit_outcome(self, checked: Checked, outcome: Outcome) -> None:
        kind, subject, via = _actor(checked.ctx.access)
        principal = checked.ctx.access.principal
        detail: dict[str, Any] = {"name": checked.op.id, "proposal_id": checked.proposal.id, "reason": outcome.code}
        if via is not None:
            detail["via_api_key"] = via
        try:
            self._audit.record(AuditEntry(
                tenant_id=checked.proposal.tenant_id, actor_kind=kind, actor_subject=subject,
                on_behalf_of=principal.on_behalf_of, action=f"operation.{checked.op.id}"[:100],
                outcome="success" if outcome.status == "succeeded" else "failed",
                resource_kind=checked.card.target.kind, resource_id=checked.card.target.id,
                run_id=checked.proposal.run_id, detail=detail,
            ))
        except Exception:  # noqa: BLE001 - the change is made and recorded on the proposal; a failed audit write is logged
            log.exception("audit_log write failed for operation %s", checked.op.id)


def _input_problem(op: Operation, ctx: OperationContext, card: Card, field: InputField, value: str) -> str | None:
    """Why `value` does not fit `field` (words that never repeat it), or None."""
    if field.kind == "secret":
        if len(value) < MIN_SCRUBBED_CHARS:  # a shorter value could not be scrubbed from a message, so none is taken
            return f"it must be at least {MIN_SCRUBBED_CHARS} characters"
        hook = getattr(op, "validate_input", None)  # optional for a secret: an entry may refuse a shape of value
        if hook is None:
            return None
        try:
            hook(ctx, field, value)
        except (ServiceError, DefinitionError) as exc:
            return one_line(str(getattr(exc, "message", None) or getattr(exc, "detail", "it is not accepted")), 200)
        return None
    if field.kind == "text":
        limit = min(field.max_chars or MAX_TEXT_INPUT_CHARS, MAX_TEXT_INPUT_CHARS)
        return None if 1 <= len(value) <= limit else f"it must be 1 to {limit} characters"
    if field.kind == "confirm_name":
        typed = unicodedata.normalize("NFC", value.strip())
        shown = unicodedata.normalize("NFC", card.target.name.strip())
        return None if typed == shown else "it is not the name shown on the card"
    if field.kind == "choice" and field.choices and value not in field.choices:
        return "it is not one of the choices"
    if field.kind == "file" or (field.kind == "choice" and field.source is not None):
        hook = getattr(op, "validate_input", None)
        if hook is None:
            return "this operation cannot take it"  # fail closed: a file or a stored thing needs its entry's own check
        try:
            hook(ctx, field, value)
        except (ServiceError, DefinitionError) as exc:
            return one_line(str(getattr(exc, "message", None) or getattr(exc, "detail", "it is not accepted")), 200)
    return None


__all__ = [
    "APPROVE_IN_STUDIO", "INPUT_INVALID", "INPUT_REQUIRED", "INPUT_UNKNOWN", "TIER3_NEEDS_PERSON", "approval_link",
    "CARD_NOT_OPEN", "CARD_REQUIRED", "CHANGED_SINCE_CARD", "CardNotOpen", "CardView", "ChangedSinceCard", "Checked",
    "OperationExecutor",
]
