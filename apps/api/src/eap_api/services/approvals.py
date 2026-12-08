"""The approvals inbox and every approval decision (agent capabilities milestone, AC.8; docs/iam.md, "Approvals").

Reading the pending_approvals projection with the events that add to each item, and recording a decision on a gated
tool call or a workflow step. REST, MCP and AG-UI all decide through this service, and nothing else calls
eap_api.approvals.decide (api_tests/test_architecture_approvals.py), so the preconditions are the same everywhere:

- an approval needs a person; an API key decides only with the `approvals:own` scope, and only for runs it started; a
  run never decides;
- `approve` on the workflow or agent the run belongs to;
- approving a card that publishes, restores or archives needs that right on the target (a schedule card: `run` on the
  workflow), `run` on every workflow the published definition runs, and an admin when it newly uses a server or a
  secret, whose grant the approval writes. A workflow publish that publishes its draft agents with it
  (`publish_agents`) needs all of that for each of those agents too.

Refusals are `ServiceError`s and `DefinitionError`s (eap_run_store), whose bodies are what the API has always answered.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime
from dataclasses import dataclass
from typing import Any, Literal

from eap_iam import APPROVALS_OWN_SCOPE, ARCHITECT_SCOPE, acting_key, key_owner
from pydantic import ValidationError
from sqlalchemy.orm import Session

from eap_api.approvals import ApprovalKind, Decision, DecisionResult
from eap_api.approvals import decide as decide_approval
from eap_api.models import AgentModel, AgentVersionModel
from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.agent_grants import AgentGrantService, PublishGrants
from eap_api.services.errors import Forbidden, NotFound
from eap_api.services.masking import mask_approval, mask_value
from eap_api.services.workflow_runs import NOT_WAITING_DETAIL as STEP_NOT_WAITING
from eap_api.services.workflow_runs import canonical_json, resume_data_errors
from eap_api.services.workflow_tool_access import require_workflow_tool_run
from eap_api.workflows.models import WorkflowModel, WorkflowVersionModel
from eap_api.ports import RunLauncher
from eap_run_store import AgentMessageStore, ApprovalStore, AuditEntry, AuditStore, EventLog, InvalidRunCursor, RunStore, ScheduleStore
from eap_run_store.approvals import decision_event_key
from eap_run_store.cursor import MAX_CURSOR_LENGTH
from eap_run_store.definition_errors import refuse
from eap_run_store.store import TERMINAL_RUN_STATUSES
from eap_run_store.sub_workflows import referenced_workflow_ids
from eap_run_store.workflow_checks import agents_to_publish
from eap_schemas.agent_messages import ASK_PARENT_TOOL_NAME
from eap_schemas.workflows import MAX_WORKFLOW_INPUT_BYTES, WorkflowSpec

log = logging.getLogger("eap_api.approvals")

# The longest comment a decision takes, whatever records it (REST, MCP, AG-UI `resume[].payload.reason`).
MAX_DECISION_COMMENT_CHARS = 2000
AUDIT_ACTION = "approval_decision"

# An inbox cursor carries a provider-chosen tool call id, so it may run longer than a run cursor
# (eap_run_store.approvals.ApprovalCursor.decode accepts up to 4x).
MAX_APPROVAL_CURSOR_CHARS = 4 * MAX_CURSOR_LENGTH
MAX_APPROVAL_LIMIT = ApprovalStore.MAX_LIMIT

RUN_NOT_FOUND_DETAIL = "Run not found"
TOOL_CALL_NOT_FOUND_DETAIL = "Tool call not found"
ALREADY_DECIDED_DETAIL = "tool call is already decided"
NOT_WAITING_DETAIL = "tool call is not waiting for approval"
APPROVAL_NOT_FOUND_DETAIL = "Approval not found"
INVALID_CURSOR_DETAIL = "cursor is not valid; pass the previous page's next_cursor verbatim"
APPROVAL_NEEDS_PERSON = "approval_needs_person"
APPROVAL_NEEDS_PERSON_DETAIL = (
    "A person decides approvals. An API key may decide only with the approvals:own scope, and only for runs it started."
)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def approval_json(row: dict[str, Any]) -> dict[str, Any]:
    """One inbox item. `approval_key` is the tool call id (kind tool) or the step id (kind step),
    also given as `tool_call_id` / `step_id`. `root_run_id` is the workflow run for a workflow
    agent step's child run, else the run itself."""
    tool = row["kind"] == "tool"
    return {
        "run_id": str(row["run_id"]),
        "kind": row["kind"],
        "approval_key": row["approval_key"],
        "tool_call_id": row["approval_key"] if tool else None,
        "step_id": None if tool else row["approval_key"],
        "root_run_id": str(row["root_run_id"]),
        "agent_id": row["agent_id"],
        "workflow_id": row["workflow_id"],
        "tool_name": row["tool_name"],
        "args": row["args"],
        "prompt": row["prompt"],
        "status": row["status"],
        "requested_at": _iso(row["requested_at"]),
        "deadline": _iso(row["deadline"]),
        # A workflow step's wait: what happens at the deadline (null: the run fails), where `continue` goes,
        # "run" when the run's own deadline is the one that counts, and when the reminder was recorded.
        "on_timeout": row.get("on_timeout"),
        "timeout_next": row.get("timeout_next"),
        "deadline_reason": row.get("deadline_reason"),
        "reminded_at": _iso(row.get("reminded_at")),
        "decided_at": _iso(row["decided_at"]),
        "decision": row["decision"],
        "decided_by": row["decided_by"],
        "run_status": row["run_status"],
    }


@dataclass(frozen=True)
class CardRight:
    """What approving a gated call needs on its target: `action` on the definition of `kind` the argument `arg` names.
    `publishes` is what the call publishes ("draft" or "version"), None when it publishes nothing."""

    kind: str
    arg: str
    action: str
    publishes: str | None = None


# The gated calls that change a definition, by the tool name the run records (`architect__publish_agent` and
# `architect.publish_agent` are the same tool). Newly used MCP servers and secrets of what is published are listed on
# the card, and an admin's approval is the grant (docs/iam.md).
CARD_RIGHTS: dict[str, CardRight] = {
    "architect.publish_agent": CardRight("agent", "id", "publish", "draft"),
    "architect.publish_workflow": CardRight("workflow", "id", "publish", "draft"),
    "architect.restore_agent_version": CardRight("agent", "id", "publish", "version"),
    "architect.restore_workflow_version": CardRight("workflow", "id", "publish", "version"),
    "architect.archive_agent": CardRight("agent", "id", "archive"),
    "architect.archive_workflow": CardRight("workflow", "id", "archive"),
    "architect.set_workflow_schedule": CardRight("workflow", "workflow_id", "run"),
    "control.agent_publish": CardRight("agent", "agent_id", "publish", "draft"),
    "control.workflow_publish": CardRight("workflow", "workflow_id", "publish", "draft"),
    "control.agent_archive": CardRight("agent", "agent_id", "archive"),
    "control.workflow_archive": CardRight("workflow", "workflow_id", "archive"),
    # An agent's workflow management (`workflows.manage`): a resume names the schedule, whose workflow is the target.
    "workflows.publish": CardRight("workflow", "workflow_id", "publish", "draft"),
    "workflows.schedule_create": CardRight("workflow", "workflow_id", "run"),
    "workflows.schedule_resume": CardRight("workflow", "schedule_id", "run"),
    "workflows.run_now": CardRight("workflow", "workflow_id", "run"),
}


@dataclass(frozen=True)
class PendingDecision:
    """One decision an entry point asks for: `decision` in the words of its kind (eap_api.approvals.Decision)."""

    run_id: uuid.UUID | str
    kind: ApprovalKind
    key: str
    decision: Decision
    comment: str | None


class ApprovalService(AccessBound):
    def __init__(
        self, store: ApprovalStore, event_log: EventLog, launcher: RunLauncher, access: Access | None = None,
        db: Session | None = None, run_store: RunStore | None = None,
    ) -> None:
        self._store = store
        self._events = event_log
        self._launcher = launcher
        self._access = access  # None: no caller to check (see eap_api.services.access)
        self._db = db  # to read what a publish card would grant (None: no grant line)
        self._runs = run_store  # the workflow runs whose steps are decided

    # -- the publish card's grants ------------------------------------------------------------------------------

    def _publish_targets(self, tenant_id: str, row: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
        """(kind, definition id, spec) of everything approving this card publishes: the target, and with
        `publish_agents` the draft agents the workflow runs."""
        found = self._publish_target(tenant_id, row)
        return [] if found is None else [found, *self._published_agents(tenant_id, row, found)]

    def _published_agents(
        self, tenant_id: str, row: dict[str, Any], target: tuple[str, str, dict[str, Any]]
    ) -> list[tuple[str, str, dict[str, Any]]]:
        card = self._card(row)
        if self._db is None or card is None or card[0] != "architect.publish_workflow" or not card[2].get("publish_agents"):
            return []
        try:
            spec = WorkflowSpec.model_validate(target[2])
        except ValidationError:
            return []  # the publish is refused
        agents = []
        for agent in agents_to_publish(self._db.connection(), spec, tenant_id):
            found = self._db.query(AgentModel).filter(
                AgentModel.tenant_id == tenant_id, AgentModel.id == agent["agent_id"]
            ).first()
            if found is not None and isinstance(found.draft_spec, dict):
                agents.append(("agent", str(found.id), found.draft_spec))
        return agents

    def _publish_plans(self, tenant_id: str, row: dict[str, Any]) -> list[PublishGrants]:
        """What approving this publish would newly grant, one entry per published definition that newly uses something;
        empty when it is no publish, nothing can be told (an unknown definition) or the policy engine keeps no grants."""
        if self._access is None or self._db is None:
            return []
        grants = AgentGrantService(self._db, self._access, AuditStore(self._db.get_bind()))
        plans = [grants.plan(*target) for target in self._publish_targets(tenant_id, row)]
        return [plan for plan in plans if plan]

    def _require_called_workflows(self, tenant_id: str, row: dict[str, Any]) -> None:
        """Approving a publish is publishing: it needs `run` on every workflow the definition runs (a workflow's
        sub-workflow steps, an agent's workflow tools)."""
        for kind, _, spec in self._publish_targets(tenant_id, row):
            if kind == "agent":
                require_workflow_tool_run(self._access, spec)
                continue
            for child_id in referenced_workflow_ids(spec):
                acl.require(self._access, "run", "workflow", child_id)

    @staticmethod
    def _card(row: dict[str, Any]) -> tuple[str, CardRight, dict[str, Any]] | None:
        """(tool name, right, arguments) of a card that changes a definition, else None."""
        if row.get("kind") != "tool":
            return None
        name = str(row.get("tool_name") or "").replace("__", ".")
        right = CARD_RIGHTS.get(name)
        args = row.get("args") if isinstance(row.get("args"), dict) else {}
        return None if right is None else (name, right, args)

    def _definition(self, tenant_id: str, tool: str, kind: str, ref: Any) -> Any:
        """The agent or workflow row a call's argument names, the way the call reads it: the Architect's own tools
        name a slug, the control tools an id."""
        assert self._db is not None
        if not isinstance(ref, str):
            return None
        model = AgentModel if kind == "agent" else WorkflowModel
        columns = (model.slug, model.id) if tool.startswith("architect.") else (model.id, model.slug)
        for column in columns:
            row = self._db.query(model).filter(model.tenant_id == tenant_id, column == ref).first()
            if row is not None:
                return row
        return None

    def _require_card_right(self, tenant_id: str, row: dict[str, Any]) -> None:
        """The approver needs on the target what the approved call does to it. A target that cannot be told takes an
        admin."""
        card = self._card(row)
        if card is None or self._db is None:
            return
        tool, right, args = card
        ref = args.get(right.arg)
        if right.arg == "schedule_id":
            schedule = ScheduleStore(self._db.get_bind()).get(tenant_id, ref) if isinstance(ref, str) else None
            ref = None if schedule is None else schedule["workflow_id"]
        found = self._definition(tenant_id, tool, right.kind, ref)
        if found is None:
            acl.require(self._access, "manage_settings", "tenant", None)
            return
        acl.require(self._access, right.action, right.kind, str(found.id))
        target = self._publish_target(tenant_id, row)
        for _, agent_id, _spec in [] if target is None else self._published_agents(tenant_id, row, target):
            acl.require(self._access, "publish", "agent", agent_id)  # each agent published with it

    def _publish_target(self, tenant_id: str, row: dict[str, Any]) -> tuple[str, str, dict[str, Any]] | None:
        """(kind, definition id, spec) of what approving this card publishes; None when it publishes nothing or the
        definition cannot be told."""
        card = self._card(row)
        if self._db is None or card is None or card[1].publishes is None:
            return None
        tool, right, args = card
        definition = self._definition(tenant_id, tool, right.kind, args.get(right.arg))
        if definition is None:
            return None
        if right.publishes == "draft":
            spec = definition.draft_spec
        else:
            versions = AgentVersionModel if right.kind == "agent" else WorkflowVersionModel
            link = versions.agent_id if right.kind == "agent" else versions.workflow_id
            found = self._db.query(versions).filter(
                link == str(definition.id), versions.version == args.get("version")
            ).first()
            spec = None if found is None else found.spec
        return (right.kind, str(definition.id), spec) if isinstance(spec, dict) else None

    def _with_grants(self, tenant_id: str, row: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        """The inbox item with `grants` (the publish card's line) when it is a publish that newly uses something."""
        if row["status"] != "pending":
            return item
        plans = self._publish_plans(tenant_id, row)
        return {**item, "grants": PublishGrants.card(plans)} if plans else item

    def _authorize(self, action: str, agent_id: str | None, workflow_id: str | None) -> None:
        """An approval belongs to the workflow its run is part of, else to its agent."""
        if workflow_id:
            acl.require(self._access, action, "workflow", str(workflow_id))
        elif agent_id:
            acl.require(self._access, action, "agent", str(agent_id))

    def _asked_by(self, tenant_id: str, row: dict[str, Any], *, masked: bool) -> dict[str, Any] | None:
        """A child run's question: who asks, with what task, and why a person got it. The parent is named only to
        someone who may read its agent too (the card itself belongs to the child's)."""
        if self._db is None:
            return None
        found = AgentMessageStore(self._db.get_bind()).question_context(
            tenant_id, str(row["run_id"]), row["approval_key"], shown_task=mask_value if masked else None
        )
        if found is None:
            return None
        try:
            if found["parent_agent_id"] is not None:
                acl.require(self._access, "read", "agent", found["parent_agent_id"])
        except (Forbidden, NotFound):
            found |= {"parent_run_id": None, "parent_agent_id": None, "parent_agent_name": None}
        return found

    def _extras(self, tenant_id: str, row: dict[str, Any], *, detail: bool, masked: bool = False) -> dict[str, Any]:
        if row["kind"] == "tool" and row["tool_name"] == ASK_PARENT_TOOL_NAME:
            return {"summary": None, "asked_by": self._asked_by(tenant_id, row, masked=masked)}
        if row["kind"] == "tool":
            # `summary`: what the call would do, in words, as the waiting event carries it (null when the
            # tool has no summariser).
            waiting = self._events.get_event(tenant_id, row["run_id"], f"tool:{row['approval_key']}:approval:waiting")
            text = waiting.data.get("summary") if waiting is not None and isinstance(waiting.data, dict) else None
            return {"summary": text if isinstance(text, str) and text else None}
        # What a workflow step's item adds from its events: `resume_schema` (an input step: the
        # schema the person fills in; every item), and for a decided one (`detail`, the single read) the
        # audit of the decision: `comment` and `resume_data` (what was submitted) beside who and when.
        waiting = self._events.get_event(tenant_id, row["run_id"], f"step:{row['approval_key']}:waiting")
        wdata = waiting.data if waiting is not None and isinstance(waiting.data, dict) else {}
        schema = wdata.get("resume_schema")
        # `pause`: a step-by-step run's pause ("Paused after {step}", answered with Continue or Stop).
        extras: dict[str, Any] = {
            "summary": None,
            "resume_schema": schema if isinstance(schema, dict) else None,
            "pause": wdata.get("pause") is True,
        }
        if detail:
            decision = self._events.get_event(tenant_id, row["run_id"], f"step:{row['approval_key']}:decision")
            data = decision.data if decision is not None and isinstance(decision.data, dict) else {}
            extras["comment"] = data.get("comment")
            extras["resume_data"] = data.get("resume_data")
        return extras

    def list(
        self,
        tenant_id: str,
        *,
        status: Literal["pending", "decided"] = "pending",
        kind: Literal["tool", "step"] | None = None,
        agent_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
        run_id: str | None = None,
        masked: bool = False,
    ) -> dict[str, Any]:
        """The tenant's approvals: {items, next_cursor}; a cursor this API did not issue is refused (422).
        `masked`: as an MCP caller gets them (`services.masking`); Studio shows the card as it is."""
        try:
            rows, next_cursor = self._store.list(
                tenant_id, status=status, kind=kind, agent_id=agent_id, run_id=run_id, cursor=cursor, limit=limit,
                visible_agent_ids=acl.sql_ids(acl.visible(self._access, "agent")),
                visible_workflow_ids=acl.sql_ids(acl.visible(self._access, "workflow")),
            )
        except InvalidRunCursor:
            raise refuse(422, INVALID_CURSOR_DETAIL) from None
        items = [
            self._with_grants(tenant_id, r, {**approval_json(r), **self._extras(tenant_id, r, detail=True, masked=masked)})
            for r in rows
        ]
        if masked:
            items = [mask_approval(i) for i in items]
        return {"items": items, "next_cursor": next_cursor}

    def get(self, tenant_id: str, run_id: uuid.UUID, kind: str, key: str) -> dict[str, Any]:
        """One approval, pending or decided, in the inbox item's shape; 404 unknown or another tenant's."""
        row = self._store.get(tenant_id, str(run_id), kind, key)
        if row is None:
            raise refuse(404, APPROVAL_NOT_FOUND_DETAIL)
        self._authorize("read", row["agent_id"], row["workflow_id"])
        return self._with_grants(tenant_id, row, {**approval_json(row), **self._extras(tenant_id, row, detail=True)})

    # -- decisions ----------------------------------------------------------------------------------------------

    def _require_person(self, tenant_id: str, run_id: uuid.UUID | str) -> None:
        """A person decides. A key decides only with the `approvals:own` or the `architect` scope (the latter is an OAuth
        grant: the person confirmed in the chat product) and only for a run it started itself or through a run it
        started; a run never decides."""
        if self._access is None:
            return
        principal = self._access.principal
        if principal.kind in ("user", "service"):
            return
        if principal.kind == "api_key" and {APPROVALS_OWN_SCOPE, ARCHITECT_SCOPE} & set(principal.scopes):
            if self._store.run_starting_key(tenant_id, str(run_id)) == acting_key(principal):
                return
        raise Forbidden(APPROVAL_NEEDS_PERSON_DETAIL, code=APPROVAL_NEEDS_PERSON)

    def _preconditions(
        self, tenant_id: str, run_id: uuid.UUID | str, kind: ApprovalKind, key: str, decision: Decision
    ) -> list[PublishGrants]:
        """Refuse the decision this caller may not make, before anything is written; the grants approving it writes.
        A refusal is audited."""
        if self._access is None:
            return []
        target = self._store.run_target(tenant_id, str(run_id))
        if target is None:
            raise refuse(404, RUN_NOT_FOUND_DETAIL)
        try:
            self._require_person(tenant_id, run_id)
            self._authorize("approve", *target)
            if kind != "tool" or decision != "approved" or self._db is None:
                return []
            row = self._store.get(tenant_id, str(run_id), "tool", key)
            if row is None:
                return []
            self._require_card_right(tenant_id, row)
            self._require_called_workflows(tenant_id, row)
            plans = self._publish_plans(tenant_id, row)
            # A person who is not an admin cannot approve a publish that needs a grant.
            for plan in plans:
                AgentGrantService(self._db, self._access, AuditStore(self._db.get_bind())).require_approvable(plan)
            return plans
        except (Forbidden, NotFound):
            self._audit_refusal(run_id, kind, key, decision)
            raise

    # -- audit --------------------------------------------------------------------------------------------------

    def _audit_entry(
        self, run_id: uuid.UUID | str, kind: str, key: str, decision: str, outcome: str
    ) -> AuditEntry | None:
        """The audit row of a decision: who (a personal key's owner is the actor), which approval, what and the
        outcome. Never the comment or the submitted data."""
        if self._access is None:
            return None
        principal = self._access.principal
        actor_kind, actor_subject = principal.kind, principal.subject
        detail: dict[str, Any] = {"name": f"{kind}:{key}", "decision": decision}
        if principal.kind == "api_key" and key_owner(principal) is not None:
            actor_kind, actor_subject = "user", str(key_owner(principal))
            detail["via_api_key"] = principal.subject
        return AuditEntry(
            tenant_id=principal.tenant_id, actor_kind=actor_kind, actor_subject=actor_subject,
            on_behalf_of=principal.on_behalf_of, action=AUDIT_ACTION, outcome=outcome, resource_kind="runs",
            resource_id=str(run_id), run_id=str(run_id), detail=detail,
        )

    def _audit_refusal(self, run_id: uuid.UUID | str, kind: str, key: str, decision: str) -> None:
        entry = self._audit_entry(run_id, kind, key, decision, "denied")
        if entry is None or self._db is None:
            return
        try:
            AuditStore(self._db.get_bind()).record(entry)
        except Exception:  # noqa: BLE001 - the refusal stands; a failed audit write never turns it into a 500
            log.exception("audit_log write failed for a refused approval decision")

    # -- recording ----------------------------------------------------------------------------------------------

    def decide(
        self, tenant_id: str, user_id: str, request: PendingDecision, *, resume_data: Any = None,
        settled_is_fine: bool = False,
    ) -> DecisionResult:
        """Record one decision, the only way there is: the preconditions, the grants of an approved publish, the
        decision event with its audit row in one transaction, then the wake-up. `settled_is_fine`: an approval
        already decided, or of an ended run, needs no right (nothing is decided); see `decide_batch`."""
        plans: list[PublishGrants] = []
        if not (settled_is_fine and not self._open(tenant_id, request)):
            plans = self._preconditions(tenant_id, request.run_id, request.kind, request.key, request.decision)
        grants = None
        if plans:
            assert self._db is not None  # a plan is only made with a session
            grants = AgentGrantService(self._db, self._access, AuditStore(self._db.get_bind()))
            for plan in plans:
                grants.apply(plan, "approved publish")  # before the run wakes: the publish is checked against the grants
        result = decide_approval(
            self._events, self._launcher, tenant_id=tenant_id, run_id=request.run_id, kind=request.kind,
            key=request.key, decision=request.decision, decided_by=user_id, comment=request.comment,
            resume_data=resume_data,
            audit=self._audit_entry(request.run_id, request.kind, request.key, request.decision, "success"),
        )
        if grants is not None and result.outcome in ("run_not_found", "exists", "not_waiting"):
            for plan in plans:
                grants.undo(plan)  # the decision was not recorded: the approval granted nothing
        return result

    def _open(self, tenant_id: str, request: PendingDecision) -> bool:
        """Whether there is still something to decide: no decision recorded and the run not ended."""
        if self._events.get_event(tenant_id, request.run_id, decision_event_key(request.kind, request.key)) is not None:
            return False
        run = None if self._runs is None else self._runs.get_run(tenant_id, request.run_id)
        return run is None or run.get("status") not in TERMINAL_RUN_STATUSES

    def decide_batch(self, tenant_id: str, user_id: str, requests: Sequence[PendingDecision]) -> list[DecisionResult]:
        """Several decisions at once (AG-UI `resume[]`): every open one is checked before the first is recorded. An
        entry already decided, or of a run that has ended, decides nothing and needs no right to say so: its result
        is `exists` or `not_waiting`, never an error."""
        try:
            for r in requests:
                if self._open(tenant_id, r):
                    self._preconditions(tenant_id, r.run_id, r.kind, r.key, r.decision)
            return [self.decide(tenant_id, user_id, r, settled_is_fine=True) for r in requests]
        finally:
            if self._db is not None:
                self._db.close()  # the caller streams the run next: keep no pooled connection (the session reopens)

    def decide_tool(
        self,
        tenant_id: str,
        user_id: str,
        run_id: uuid.UUID,
        tool_call_id: str,
        decision: Literal["approved", "denied"],
        comment: str | None,
    ) -> dict[str, Any]:
        """Record the decision of a gated tool call and wake the run (`notified` False when the wake-up failed)."""
        result = self.decide(tenant_id, user_id, PendingDecision(run_id, "tool", tool_call_id, decision, comment))
        if result.outcome == "run_not_found":
            raise refuse(404, RUN_NOT_FOUND_DETAIL)
        if result.outcome == "exists":
            # Who got there first: a person ({decision, decided_by}) or the timeout (decision
            # "timed_out", decided_by null), and when.
            raise refuse(409, ALREADY_DECIDED_DETAIL, **(result.recorded_decision() or {}))
        if result.outcome == "not_waiting":
            if not result.waiting:
                raise refuse(404, TOOL_CALL_NOT_FOUND_DETAIL)
            raise refuse(409, NOT_WAITING_DETAIL)
        return {
            "run_id": str(run_id),
            "tool_call_id": tool_call_id,
            "decision": decision,
            "decided_by": user_id,
            "comment": comment,
            "notified": result.notified,
        }

    # -- workflow steps -----------------------------------------------------------------------------------------

    def _workflow_run(self, tenant_id: str, run_id: uuid.UUID) -> dict[str, Any]:
        """The workflow run whose step the caller may decide."""
        assert self._runs is not None  # every provider that decides steps passes the run store
        run = self._runs.get_run(tenant_id, run_id)
        if run is None or run.get("kind") != "workflow":
            raise refuse(404, RUN_NOT_FOUND_DETAIL)
        self._require_person(tenant_id, run_id)
        self._authorize("approve", None, run.get("workflow_id"))
        return run

    @staticmethod
    def _step_not_waiting(result: DecisionResult) -> Any:
        # Same text as always; an earlier decision (a person's or the timeout's) is added.
        return refuse(409, STEP_NOT_WAITING, **(result.recorded_decision() or {}))

    def decide_step(
        self, tenant_id: str, user_id: str, run_id: uuid.UUID, step_id: str, decision: str, comment: str | None
    ) -> dict[str, Any]:
        """Approve or reject a waiting approval step (decision "approved" | "rejected")."""
        self._workflow_run(tenant_id, run_id)
        # The shared decision helper (eap_api.approvals, AC.8): the decision event and its
        # pending_approvals projection update in one transaction, then the wake-up.
        result = self.decide(
            tenant_id, user_id, PendingDecision(run_id, "step", step_id, decision, comment)  # type: ignore[arg-type]
        )
        if result.outcome == "run_not_found":
            raise refuse(404, RUN_NOT_FOUND_DETAIL)
        if result.outcome == "data_required":
            raise refuse(422, [{"loc": ["path", "step_id"], "msg": "this step takes data: answer it with .../resume",
                                "type": "resume_data_required"}])  # type: ignore[arg-type]
        if result.outcome != "created":
            raise self._step_not_waiting(result)
        return {
            "run_id": str(run_id),
            "step_id": step_id,
            "decision": decision,
            "decided_by": user_id,
            "comment": comment,
            "notified": result.notified,
        }

    def resume_step(
        self, tenant_id: str, user_id: str, run_id: uuid.UUID, step_id: str, data: dict[str, Any], comment: str | None
    ) -> dict[str, Any]:
        """Answer a waiting input step with `data` (validated against the step's resume_schema)."""
        run = self._workflow_run(tenant_id, run_id)
        waiting = self._events.get_event(tenant_id, run_id, f"step:{step_id}:waiting")
        waiting_data = waiting.data if waiting is not None and isinstance(waiting.data, dict) else {}
        schema = waiting_data.get("resume_schema")
        earlier = (
            self._events.get_event(tenant_id, run_id, decision_event_key("step", step_id))
            if waiting is not None else None
        )
        if earlier is not None:
            raise self._step_not_waiting(DecisionResult("exists", event=earlier))
        if waiting is None or run.get("status") in TERMINAL_RUN_STATUSES:
            raise refuse(409, STEP_NOT_WAITING)
        if not isinstance(schema, dict):
            raise refuse(409, "step takes no data: approve or reject it")
        errors = resume_data_errors(schema, data)
        if not errors and len(canonical_json(data).encode("utf-8")) > MAX_WORKFLOW_INPUT_BYTES:
            errors = [{"loc": ["body", "data"], "msg": f"data must be at most {MAX_WORKFLOW_INPUT_BYTES // 1024} KiB as JSON",
                       "type": "too_long"}]
        if errors:
            raise refuse(422, errors)  # type: ignore[arg-type]
        result = self.decide(
            tenant_id, user_id, PendingDecision(run_id, "step", step_id, "approved", comment), resume_data=data
        )
        if result.outcome == "run_not_found":
            raise refuse(404, RUN_NOT_FOUND_DETAIL)
        if result.outcome != "created":
            raise self._step_not_waiting(result)
        return {
            "run_id": str(run_id),
            "step_id": step_id,
            "decision": "approved",
            "decided_by": user_id,
            "decided_at": (result.recorded_decision() or {}).get("decided_at"),
            "comment": comment,
            "notified": result.notified,
        }
