"""Recording a decision on an approval a run waits for: one helper for both kinds. Only the approval service
(eap_api.services.approvals) calls it: it holds the preconditions of every decision.

`decide` records the decision event under the run-row lock, with its pending_approvals projection
update in the same transaction (EventLog.append_step_decision / append_tool_decision, 0014), and
only then sends the wake-up through the launcher. The decision event is the source of truth and
the message is only a wake-up: when the send fails the decision still stands (`notified` is
False) and the waiting worker picks it up at its next poll.

- kind `step` (a workflow approval step, key = step id): event `step:{step_id}:decision`, type
  step_approved | step_rejected, data {step_id, decided_by, comment}; wake-up
  `launcher.notify_approval` on topic `approval:{step_id}` of the DBOS workflow named in the
  step_waiting event (a parallel branch's child workflow, or the run).
- kind `tool` (an agent run's gated tool call, key = tool call id): event
  `tool:{tool_call_id}:approval:decision`, type tool_approved | tool_denied, data {tool_call_id,
  decided_by, comment}; wake-up `launcher.notify_tool_approval` on topic
  `tool_approval:{run_id}` of the DBOS workflow named in the tool_approval_waiting event (else the
  run's own, workflow id = run id).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from eap_observability.redaction import log_failure
from eap_run_store import AuditEntry, EventLog, RunNotFound
from eap_run_store.approvals import DECISION_BY_EVENT_TYPE, waiting_event_key
from eap_schemas import RunEvent

from eap_api.ports import RunLauncher

log = logging.getLogger("eap_api")

ApprovalKind = Literal["tool", "step"]
# The route's word: a workflow step is "approved" | "rejected", a tool call "approved" | "denied".
Decision = Literal["approved", "rejected", "denied"]
DecisionOutcome = Literal["created", "exists", "not_waiting", "run_not_found", "data_required", "no_data_expected"]

_EVENT_TYPES: dict[tuple[str, str], str] = {
    ("step", "approved"): "step_approved",
    ("step", "rejected"): "step_rejected",
    ("tool", "approved"): "tool_approved",
    ("tool", "denied"): "tool_denied",
}


@dataclass(frozen=True)
class DecisionResult:
    """What `decide` did. `outcome`: `created` (this call recorded the decision), `exists` (a
    decision was already recorded, by a person or by the timeout), `not_waiting` (no waiting event
    for this key, or the run has ended) or `run_not_found` (unknown run or another tenant's).
    `waiting` tells, for `not_waiting`, whether the waiting event exists at all (so a route can
    answer 404 for a key that never waited and 409 for one that no longer does). `data_required`:
    the step is an input step (its waiting event carries a `resume_schema`) and an approval came
    without data; `no_data_expected`: data came for a step that takes none. Neither records
    anything. `notified` is True
    only when the wake-up was sent. `event` is the decision event: the one this call wrote
    (`created`) or the earlier one (`exists`), else None."""

    outcome: DecisionOutcome
    waiting: bool = False
    notified: bool = False
    event: RunEvent | None = None
    operation: dict[str, Any] | None = None  # an operation card carried out with the approval: {status, code, message, ids}

    def recorded_decision(self) -> dict[str, Any] | None:
        """Who decided and when, from `event`: {decision: approved | denied | timed_out,
        decided_by (None for a timeout, which no person decided), decided_at (ISO 8601)}; None
        without an event. A rejected workflow step reads `denied`, as in the inbox."""
        if self.event is None:
            return None
        data = self.event.data if isinstance(self.event.data, dict) else {}
        return {
            "decision": DECISION_BY_EVENT_TYPE.get(self.event.type),
            "decided_by": data.get("decided_by"),
            "decided_at": self.event.ts.isoformat() if self.event.ts is not None else None,
        }


def decide(
    event_log: EventLog,
    launcher: RunLauncher,
    *,
    tenant_id: str,
    run_id: UUID | str,
    kind: ApprovalKind,
    key: str,
    decision: Decision,
    decided_by: str,
    comment: str | None,
    resume_data: Any = None,
    audit: AuditEntry | None = None,
    notify: bool = True,
    in_transaction: Callable[[Any], None] | None = None,
    checked_facts: dict[str, Any] | None = None,
) -> DecisionResult:
    """Record `decision` on the approval (`kind`, `key`) of the tenant's run (with the `audit` row, in the
    same transaction), then wake the waiting workflow. Never raises for an ordinary outcome; see DecisionResult. A failed wake-up is logged
    (code `approval_notify_failed`) and leaves `notified` False.

    `notify=False` records the decision and sends no wake-up: the caller sends it with `wake` once it has done what the
    decision means (an operation card is carried out in the approver's request first, so the run wakes to the result).
    `checked_facts`: what the decider was checked for, kept in the decision event for the approved call to read.

    `in_transaction(session)` (a tool call's decision only) runs in the decision's own transaction when this call
    records it; if it raises, nothing is recorded and the error propagates."""
    try:
        event_type = _EVENT_TYPES[(kind, decision)]
    except KeyError:
        raise ValueError(f"{decision!r} is not a decision for a {kind} approval") from None
    id_field = "tool_call_id" if kind == "tool" else "step_id"
    data = {id_field: key, "decided_by": decided_by, "comment": comment}
    if kind == "step":
        # An input step (its waiting event holds a resume_schema) is answered with data, never
        # approved bare; an approval step takes none. A rejection is fine for both.
        first = event_log.get_event(tenant_id, run_id, waiting_event_key("step", key))
        takes_data = first is not None and isinstance(first.data, dict) and "resume_schema" in first.data
        if decision == "approved" and takes_data and resume_data is None:
            return DecisionResult("data_required", waiting=True)
        if resume_data is not None and first is not None and not takes_data:
            return DecisionResult("no_data_expected", waiting=True)
    if resume_data is not None:
        data["resume_data"] = resume_data
    data.update(checked_facts or {})
    if in_transaction is not None and kind != "tool":
        raise ValueError("only a tool call's decision takes an in_transaction hook")
    try:
        if kind == "tool":
            outcome, event = event_log.append_tool_decision(
                tenant_id, run_id, key, event_type, data, audit=audit, in_transaction=in_transaction
            )
        else:
            outcome, event = event_log.append_step_decision(tenant_id, run_id, key, event_type, data, audit=audit)
    except RunNotFound:
        return DecisionResult("run_not_found")
    waiting = event_log.get_event(tenant_id, run_id, waiting_event_key(kind, key))
    if outcome != "created":
        return DecisionResult(outcome, waiting=waiting is not None, event=event)
    notified = wake(
        launcher, event_log, tenant_id=tenant_id, run_id=run_id, kind=kind, key=key, decision=decision, waiting=waiting
    ) if notify else False
    log.info("run %s %s approval %s %s by %s", run_id, kind, key, decision, decided_by)
    return DecisionResult("created", waiting=True, notified=notified, event=event)


def wake(
    launcher: RunLauncher,
    event_log: EventLog,
    *,
    tenant_id: str,
    run_id: UUID | str,
    kind: ApprovalKind,
    key: str,
    decision: Decision,
    waiting: RunEvent | None = None,
) -> bool:
    """Send the wake-up of a recorded decision to the workflow that waits for it; True when it was sent. A failed
    send is logged (code `approval_notify_failed`) and answers False: the decision is durable and the waiting worker
    picks it up at its next poll. `waiting` is the waiting event when the caller has it."""
    if waiting is None:
        waiting = event_log.get_event(tenant_id, run_id, waiting_event_key(kind, key))
    waiting_data = waiting.data if waiting is not None and isinstance(waiting.data, dict) else {}
    target = str(waiting_data.get("workflow_id") or run_id)
    try:
        if kind == "tool":
            launcher.notify_tool_approval(
                run_id=str(run_id), tool_call_id=key, decision=decision, workflow_id=target
            )
        else:
            launcher.notify_approval(workflow_id=target, step_id=key, decision=decision)
    except Exception as exc:  # noqa: BLE001 - the decision is durable; the worker polls for it
        log_failure(
            log, "approval wake-up failed", exc, code="approval_notify_failed", level=logging.ERROR,
            run_id=str(run_id), tenant_id=tenant_id,
        )
        return False
    return True


__all__ = ["ApprovalKind", "Decision", "DecisionResult", "decide", "wake"]
