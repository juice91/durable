"""Workflow management by an agent (the `workflows.manage` capability, docs/agents/supervision.md).

The business logic behind routes/agent_workflows.py. The caller is a live agent run (a run token the identity plug-in
verified); this service decides what that run may do:

* **as whom**: the identity plug-in's principal of the run. A run an API key started (itself or through a run it
  started) acts with that key's rights as they are now, never its creator's: it reads with `mcp` or `manage` and changes
  with `manage`, and the policy engine and allowlists decide the rest. Any other run acts for the person who started the
  top of its chain, with their current rights; a run nobody started (a schedule, a webhook, a legacy run) may read what
  the policy engine lets it and change nothing; an eval changes nothing. Every operation then goes through the same
  services, and the same policy engine, as a person's or a key's call to the API.
* **when a person is asked**: publishing and activating need an approved tool call unless the agent's
  `change_approval` is `first_publish` and the agent's own first publish of the workflow was approved. A change that
  widens what runs can use always needs one (`eap_schemas.supervision.widening_reasons`, and what an approval would
  newly grant). `assess` tells the worker whether to open an approval card; the action checks again here, against the
  recorded decision and the exact draft or version the card was for, so nothing in a prompt or a worker can skip it.

Every change, and every refused one, leaves an audit row naming the run.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from eap_iam import Principal, acting_key, key_owner
from eap_run_store import (
    AgentSupervisionStore,
    Assessment,
    AuditEntry,
    AuditStore,
    EventLog,
    ManagingRun,
    RunStore,
    ScheduleStore,
)
from eap_run_store.actor import RunActor
from eap_run_store.approvals import decision_event_key
from eap_run_store.definition_errors import DefinitionError
from eap_run_store.definitions import publish_workflow
from eap_run_store.sub_workflows import referenced_specs
from eap_schemas.secrets import secret_names
from eap_schemas.supervision import (
    WORKFLOW_MANAGEMENT_ACTIONS,
    WORKFLOW_MANAGEMENT_GATED_ACTIONS,
    WORKFLOW_MANAGEMENT_TOOL_PREFIX,
    effective_supervision,
    widening_reasons,
)
from eap_schemas.workflows import WorkflowSpec

from eap_api.ports import RunLauncher
from eap_api.services.access import Access
from eap_api.services.agent_grants import AgentGrantService
from eap_api.services.authz import AuthzService
from eap_api.services.errors import Conflict, Forbidden, InvalidInput, NotFound, ServiceError
from eap_api.services.schedules import ScheduleService
from eap_api.services.workflow_runs import WorkflowRunService
from eap_api.services.workflows import WorkflowService
from eap_api.text_checks import unstorable_strings
from eap_api.workflows.models import WorkflowModel, WorkflowVersionModel

APPROVAL_REQUIRED = "approval_required"
CHANGED_SINCE_APPROVAL = "changed_since_approval"
MANAGEMENT_ACTIONS = WORKFLOW_MANAGEMENT_ACTIONS
GATED_ACTIONS = WORKFLOW_MANAGEMENT_GATED_ACTIONS
_READS = frozenset({"list", "get", "validate", "schedule_list"})
_MAX_SUMMARY = 1800


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NoArgs(_Args):
    pass


class WorkflowRef(_Args):
    workflow_id: str = Field(min_length=1, max_length=64)


class SaveDraft(_Args):
    spec: dict[str, Any]
    workflow_id: str | None = Field(default=None, min_length=1, max_length=64)
    confirm: bool = False


class RunNow(WorkflowRef):
    input: dict[str, Any] = Field(default_factory=dict)


class ScheduleList(_Args):
    workflow_id: str | None = Field(default=None, min_length=1, max_length=64)


class ScheduleCreate(WorkflowRef):
    name: str = Field(min_length=1, max_length=100)
    cron: str = Field(min_length=1, max_length=100)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    input: dict[str, Any] = Field(default_factory=dict)


class ScheduleRef(_Args):
    schedule_id: str = Field(min_length=1, max_length=64)


_ARGS: dict[str, type[_Args]] = {
    "list": NoArgs, "get": WorkflowRef, "save_draft": SaveDraft, "validate": WorkflowRef, "publish": WorkflowRef,
    "run_now": RunNow, "schedule_list": ScheduleList, "schedule_create": ScheduleCreate,
    "schedule_pause": ScheduleRef, "schedule_resume": ScheduleRef, "schedule_delete": ScheduleRef,
}


@dataclass(frozen=True)
class Decision:
    """Whether an action needs approval, why, what it acts on (`subject_hash`) and the card's words."""

    reasons: tuple[str, ...]
    subject_hash: str
    summary: str
    revision: int | None = None  # the draft revision a publish was decided on

    @property
    def needs_approval(self) -> bool:
        return bool(self.reasons)


@dataclass
class _Call:
    run: ManagingRun
    tenant: str
    principal: Principal
    access: Access
    tool_call_id: str | None


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


class AgentWorkflowService:
    def __init__(
        self, session: Session, authz: AuthzService, runs: RunStore, event_log: EventLog, launcher: RunLauncher,
        schedules: ScheduleStore, store: AgentSupervisionStore, audit: AuditStore,
    ) -> None:
        self._db = session
        self._authz = authz
        self._runs = runs
        self._events = event_log
        self._launcher = launcher
        self._schedules = schedules
        self._store = store
        self._audit = audit

    # ------------------------------------------------------------------------------------- entry points

    def assess(self, caller: Principal, run_id: str, action: str, args: dict[str, Any], tool_call_id: str | None) -> dict[str, Any]:
        """Whether this call needs a person's approval; what a card would show is recorded for the call."""
        if action not in GATED_ACTIONS:
            raise NotFound("no such gated action")
        if not tool_call_id:
            raise InvalidInput("assess needs the tool call id", code="invalid_tool_call_id")
        parsed = self._parse(action, args)
        call = self._call(caller, run_id, tool_call_id, write=True)
        decision = self._decide(call, action, parsed)
        self._store.record_assessment(call.tenant, call.run.run_id, tool_call_id, Assessment(
            action, _hash(parsed.model_dump(mode="json")), decision.subject_hash, decision.needs_approval,
            decision.reasons, decision.summary,
        ))
        return {"needs_approval": decision.needs_approval, "reasons": list(decision.reasons), "summary": decision.summary}

    def perform(self, caller: Principal, run_id: str, action: str, args: dict[str, Any], tool_call_id: str | None) -> dict[str, Any]:
        """One management action as the run's principal; a change, or its refusal, is audited."""
        if action not in _ARGS:
            raise NotFound("no such action")
        parsed = self._parse(action, args)
        write = action not in _READS
        run = self._managing_run(caller, run_id)
        target = _Target(getattr(parsed, "workflow_id", None), getattr(parsed, "schedule_id", None))
        try:
            call = self._call(caller, run_id, tool_call_id, write=write, run=run)
            result = getattr(self, f"_{action}")(call, parsed, target)
        except (ServiceError, DefinitionError) as exc:
            if write:
                self._record(caller, run, action, target, _outcome(exc), _code(exc))
            raise
        if write and result.get("status") != "needs_confirmation":
            self._record(caller, run, action, target, "success", None)
        return result

    # ------------------------------------------------------------------------------------- who

    @staticmethod
    def _parse(action: str, args: dict[str, Any]) -> _Args:
        if unstorable_strings(args):
            raise InvalidInput("an argument holds a character the database cannot store", code="invalid_arguments")
        try:
            return _ARGS[action].model_validate(args)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'args'}: {e['msg']}"
                for e in exc.errors(include_input=False, include_url=False)[:6]
            )
            raise InvalidInput(problems, code="invalid_arguments") from None

    def _managing_run(self, caller: Principal, run_id: str) -> ManagingRun:
        run = self._store.managing_run(caller.tenant_id, run_id)
        if run is None:  # it ended since the identity step
            raise Forbidden("the run is not live", code="run_not_live")
        return run

    def _call(
        self, caller: Principal, run_id: str, tool_call_id: str | None, *, write: bool, run: ManagingRun | None = None
    ) -> _Call:
        run = run or self._managing_run(caller, run_id)
        principal = self._principal(caller, run, write)
        access = Access(self._authz, principal)
        if write:
            if not access.allowed("write", "tenant", None):
                raise Forbidden("the person this run acts for may only read", code="forbidden")
        return _Call(run, caller.tenant_id, principal, access, tool_call_id)

    @staticmethod
    def _principal(caller: Principal, run: ManagingRun, write: bool) -> Principal:
        """The principal the services decide for: the identity plug-in's, once the run may do this kind of thing."""
        if write and run.root.run_kind == "eval":
            raise Forbidden("an eval run changes nothing", code="eval_run")
        if acting_key(caller) is not None:
            # The scopes the control plane asks of a key (the engine and the allowlists decide the rest).
            needed = "manage" if write else "mcp"
            if not caller.scopes & ({"manage"} if write else {"mcp", "manage"}):
                raise Forbidden(f"the API key that started this run lacks the {needed} scope", code="scope_required")
        elif write and caller.on_behalf_of is None:
            raise Forbidden("this run was not started by a person or an API key, so it may not change anything", code="no_actor")
        return caller

    @staticmethod
    def _user_id(principal: Principal) -> str:
        """Who a change is recorded as made by: the person, or the tenant key."""
        key = acting_key(principal)
        if key is not None and key_owner(principal) is None:
            return f"apikey:{key}"
        return str(principal.on_behalf_of or principal.subject)

    def _record(
        self, caller: Principal, run: ManagingRun, action: str, target: _Target, outcome: str, reason: str | None
    ) -> None:
        detail: dict[str, Any] = {"name": f"agent:{run.agent_id}"}
        if reason:
            detail["reason"] = reason
        key = acting_key(caller)
        if key is not None:
            detail["via_api_key"] = key
        schedule = action.startswith("schedule_")
        self._db.rollback()  # the audit store takes its own connection: hold none of this one while it does
        self._audit.record(AuditEntry(
            tenant_id=caller.tenant_id, actor_kind="run", actor_subject=caller.subject, on_behalf_of=caller.on_behalf_of,
            action=f"agent_workflow.{action}", outcome=outcome, run_id=run.run_id,
            resource_kind="schedule" if schedule else "workflow",
            resource_id=target.schedule_id if schedule else target.workflow_id, detail=detail,
        ))

    # ------------------------------------------------------------------------------------- services

    def _workflows(self, call: _Call) -> WorkflowService:
        return WorkflowService(self._db, call.access)

    def _schedule_service(self, call: _Call) -> ScheduleService:
        return ScheduleService(self._db, self._schedules, call.access)

    def _workflow(self, call: _Call, ref: str) -> tuple[dict[str, Any], int]:
        """The workflow `ref` (its id, or the slug the Architect gave it) the caller may read, and its revision."""
        try:
            uuid.UUID(ref)
        except ValueError:
            row = self._db.query(WorkflowModel.id).filter(
                WorkflowModel.tenant_id == call.tenant, WorkflowModel.slug == ref).first()
            if row is None:
                raise NotFound("Workflow not found") from None
            ref = str(row.id)
        return self._workflows(call).get(call.tenant, ref)

    def _latest(self, tenant: str, workflow_id: str) -> WorkflowVersionModel | None:
        return (
            self._db.query(WorkflowVersionModel)
            .filter(WorkflowVersionModel.workflow_id == workflow_id, WorkflowVersionModel.tenant_id == tenant)
            .order_by(WorkflowVersionModel.version.desc()).first()
        )

    def _closure(self, tenant: str, spec: dict[str, Any]) -> list[dict[str, Any]]:
        return [spec, *referenced_specs(self._db.connection(), tenant, spec)]

    # ------------------------------------------------------------------------------------- the policy

    def _decide(self, call: _Call, action: str, args: Any) -> Decision:
        if action == "publish":
            return self._decide_publish(call, args)
        if action == "schedule_resume":
            schedule = self._schedule(call, args.schedule_id)
            return self._decide_activation(call, action, schedule["workflow_id"], schedule["input"], schedule)
        if action == "schedule_create":
            workflow, _ = self._workflow(call, args.workflow_id)
            return self._decide_activation(call, action, workflow["id"], args.input, None, name=args.name)
        return self._decide_run_now(call, args)

    def _standing_reason(self, call: _Call, workflow_id: str) -> str | None:
        """Why the agent's settings alone ask for approval, or None when `first_publish` lets this workflow through."""
        mode = "every_change" if call.run.is_draft else effective_supervision(call.run.spec).change_approval
        if mode == "every_change":
            return "this agent asks before every change"
        managed = self._store.managed(call.tenant, call.run.agent_id, workflow_id)
        if managed is None or not managed.created:
            return "this agent did not create the workflow"
        if managed.approved_version is None:
            return "this is the first publish of the workflow by this agent"
        return None

    def _grant_reasons(self, call: _Call, workflow_id: str, spec: dict[str, Any]) -> list[str]:
        plan = AgentGrantService(self._db, call.access, self._audit).plan("workflow", workflow_id, spec)
        return [f"needs a grant: {plan.describe()}"] if plan else []

    def _decide_publish(self, call: _Call, args: WorkflowRef) -> Decision:
        workflow, revision = self._workflow(call, args.workflow_id)
        wid = workflow["id"]
        call.access.require("publish", "workflow", wid)
        draft = workflow["draft_spec"]
        if not isinstance(draft, dict):
            raise Conflict("the workflow has no draft", code="no_draft")
        latest = self._latest(call.tenant, wid)
        reasons: list[str] = []
        standing = self._standing_reason(call, wid)
        if standing is not None:
            reasons.append(standing)
        else:
            managed = self._store.managed(call.tenant, call.run.agent_id, wid)
            if managed is None or managed.draft_hash != _hash(draft):
                reasons.append("someone else changed the draft after this agent saved it")
        old = [] if latest is None else self._closure(call.tenant, latest.spec)
        reasons += widening_reasons(old, self._closure(call.tenant, draft))
        reasons += self._grant_reasons(call, wid, draft)
        next_version = 1 if latest is None else latest.version + 1
        what = f"Publish workflow {workflow['name']!r} as version {next_version}, live for every run."
        return Decision(tuple(reasons), _hash(draft), _summary(what, reasons), revision)

    def _decide_activation(
        self, call: _Call, action: str, workflow_id: str, value: Any, schedule: dict[str, Any] | None,
        name: str | None = None,
    ) -> Decision:
        workflow, _ = self._workflow(call, workflow_id)
        wid = workflow["id"]
        call.access.require("run", "workflow", wid)
        latest = self._latest(call.tenant, wid)
        if latest is None:
            raise Conflict("publish the workflow first: a schedule runs its latest published version", code="not_published")
        reasons: list[str] = []
        standing = self._standing_reason(call, wid)
        if standing is not None:
            reasons.append(standing)
        reasons += self._secret_reasons(value)
        reasons += self._grant_reasons(call, wid, latest.spec)
        subject: dict[str, Any] = {"version": latest.version, "spec_hash": latest.spec_hash}
        if schedule is not None:
            subject["schedule"] = {k: schedule.get(k) for k in ("id", "cron", "timezone", "input", "revision")}
            what = (f"Resume schedule {schedule['name']!r} of workflow {workflow['name']!r} "
                    f"(cron {schedule['cron']}, {schedule['timezone']}): it then starts runs by itself.")
        else:
            what = f"Create schedule {name!r} on workflow {workflow['name']!r}: it then starts runs by itself."
        return Decision(tuple(reasons), _hash(subject), _summary(what, reasons))

    def _decide_run_now(self, call: _Call, args: RunNow) -> Decision:
        workflow, _ = self._workflow(call, args.workflow_id)
        wid = workflow["id"]
        call.access.require("run", "workflow", wid)
        latest = self._latest(call.tenant, wid)
        reasons = self._secret_reasons(args.input)
        subject = None if latest is None else {"version": latest.version, "spec_hash": latest.spec_hash}
        return Decision(tuple(reasons), _hash(subject), _summary(f"Run workflow {workflow['name']!r} now.", reasons))

    @staticmethod
    def _secret_reasons(value: Any) -> list[str]:
        return [f"passes a secret in its input: {name}" for name in secret_names(value, embedded=True)]

    def _require_approval(self, call: _Call, action: str, args: _Args, decision: Decision) -> bool:
        """True when a person approved exactly this call; False when none was needed; refused otherwise."""
        if not decision.needs_approval:
            return False
        required = Conflict(
            f"a person has to approve this: {'; '.join(decision.reasons)}", code=APPROVAL_REQUIRED)
        call_id = call.tool_call_id
        if not call_id:
            raise required
        run_id = call.run.run_id
        waiting = self._events.get_event(call.tenant, run_id, f"tool:{call_id}:approval:waiting")
        decided = self._events.get_event(call.tenant, run_id, decision_event_key("tool", call_id))
        shown = self._store.assessment(call.tenant, run_id, call_id)
        if (
            waiting is None or decided is None or shown is None or decided.type != "tool_approved"
            or str(waiting.data.get("tool_name")) != WORKFLOW_MANAGEMENT_TOOL_PREFIX + action
            or shown.action != action or shown.args_hash != _hash(args.model_dump(mode="json"))
        ):
            raise required
        if shown.subject_hash != decision.subject_hash:
            raise Conflict(
                "what was approved changed after the approval card was shown; call again to ask for the new one",
                code=CHANGED_SINCE_APPROVAL,
            )
        return True

    # ------------------------------------------------------------------------------------- actions

    def _list(self, call: _Call, args: NoArgs, target: _Target) -> dict[str, Any]:
        mine = self._store.created_by(call.tenant, call.run.agent_id)
        return {"workflows": [
            {**{k: w[k] for k in ("id", "name", "latest_version", "archived")}, "mine": w["id"] in mine,
             "draft_pending": w["draft_spec"] is not None and w["latest_version"] is None}
            for w in self._workflows(call).list(call.tenant)
        ]}

    def _get(self, call: _Call, args: WorkflowRef, target: _Target) -> dict[str, Any]:
        workflow, _ = self._workflow(call, args.workflow_id)
        wid = workflow["id"]
        latest = self._latest(call.tenant, wid)
        managed = self._store.managed(call.tenant, call.run.agent_id, wid)
        return {
            "id": wid, "name": workflow["name"], "archived": workflow["archived"],
            "mine": managed is not None and managed.created, "draft_spec": workflow["draft_spec"],
            "published_version": None if latest is None else latest.version,
            "published_spec": None if latest is None else latest.spec,
            "draft_pending": latest is None or latest.spec != workflow["draft_spec"],
        }

    def _save_draft(self, call: _Call, args: SaveDraft, target: _Target) -> dict[str, Any]:
        try:
            spec = WorkflowSpec.model_validate(args.spec)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'spec'}: {e['msg']}"
                for e in exc.errors(include_input=False, include_url=False)[:6]
            )
            raise InvalidInput(problems, code="invalid_spec") from None
        if args.workflow_id is None:
            workflow, revision = self._workflows(call).create(call.tenant, spec)
            target.workflow_id = workflow["id"]
            self._store.saved_draft(
                call.tenant, call.run.agent_id, workflow["id"], _hash(workflow["draft_spec"]), created=True)
            return {"id": workflow["id"], "status": "draft", "revision": revision, "mine": True}
        workflow, revision = self._workflow(call, args.workflow_id)
        wid = target.workflow_id = workflow["id"]
        call.access.require("edit", "workflow", wid)
        if workflow["archived"]:
            raise Conflict("the workflow is archived; it cannot be edited", code="archived")
        managed = self._store.managed(call.tenant, call.run.agent_id, wid)
        latest = self._latest(call.tenant, wid)
        draft = workflow["draft_spec"]
        someone_elses = (
            draft is not None and (latest is None or latest.spec != draft)
            and (managed is None or managed.draft_hash != _hash(draft))
        )
        if someone_elses and not args.confirm:
            return {
                "status": "needs_confirmation", "reason": "edited_by_someone_else", "id": wid,
                "message": "The draft has unpublished changes this agent did not make. Tell the person, and save "
                           "again with confirm: true only after they say yes.",
            }
        saved, revision = self._workflows(call).replace_draft(call.tenant, wid, spec, revision)
        self._store.saved_draft(call.tenant, call.run.agent_id, wid, _hash(saved["draft_spec"]))
        return {"id": wid, "status": "draft", "revision": revision, "mine": managed is not None and managed.created}

    def _validate(self, call: _Call, args: WorkflowRef, target: _Target) -> dict[str, Any]:
        """A publish of the draft that is rolled back: the real checks and warnings, nothing kept."""
        workflow, _ = self._workflow(call, args.workflow_id)
        wid = workflow["id"]
        errors: list[str] = []
        warnings: list[str] = []
        try:
            result = publish_workflow(self._db.connection(), call.tenant, wid, created_by=self._user_id(call.principal))
            warnings = [w["message"] for w in result.warnings]
        except DefinitionError as exc:
            errors = [_detail(exc)]
        finally:
            self._db.rollback()
        approval: dict[str, Any] = {"needed": None, "reasons": []}
        if not errors and call.access.allowed("publish", "workflow", wid):
            decision = self._decide_publish(call, WorkflowRef(workflow_id=wid))
            approval = {"needed": decision.needs_approval, "reasons": list(decision.reasons)}
        return {"id": wid, "valid": not errors, "errors": errors, "warnings": warnings, "approval": approval}

    def _publish(self, call: _Call, args: WorkflowRef, target: _Target) -> dict[str, Any]:
        decision = self._decide_publish(call, args)
        wid = target.workflow_id = self._workflow(call, args.workflow_id)[0]["id"]
        approved = self._require_approval(call, "publish", args, decision)
        version, _ = self._workflows(call).publish(
            call.tenant, self._user_id(call.principal), wid, expected_revision=decision.revision,
            created_via=f"agent:{call.run.agent_id}:{call.run.run_id}",
        )
        if approved:
            self._store.approved_publish(call.tenant, call.run.agent_id, wid, version["version"])
        return {"workflow_id": wid, "version": version["version"], "status": "published",
                "warnings": [w["message"] for w in version["warnings"]]}

    def _run_now(self, call: _Call, args: RunNow, target: _Target) -> dict[str, Any]:
        decision = self._decide_run_now(call, args)
        wid = target.workflow_id = self._workflow(call, args.workflow_id)[0]["id"]
        self._require_approval(call, "run_now", args, decision)
        root = call.run.root
        # The new run acts as whoever started this chain, so a key's limits (or a person) stay with what it starts.
        actor = RunActor(
            kind=str(root.started_by_kind), subject=str(root.principal).removeprefix(f"{root.started_by_kind}:"),
            on_behalf_of=root.on_behalf_of, roles=root.roles, key_id=call.run.key_id,
        )
        run_id = uuid.uuid5(uuid.UUID(call.run.run_id), call.tool_call_id) if call.tool_call_id else None
        runs = WorkflowRunService(self._db, self._runs, self._events, self._launcher, call.access)
        return runs.start(call.tenant, uuid.UUID(wid), args.input, run_id=run_id, actor=actor)

    def _schedule(self, call: _Call, schedule_id: str) -> dict[str, Any]:
        """A schedule of the tenant whose workflow the caller may read."""
        row = self._schedules.get(call.tenant, schedule_id)
        if row is None or not call.access.allowed("read", "workflow", row["workflow_id"]):
            raise NotFound("Schedule not found")
        return row

    def _schedule_list(self, call: _Call, args: ScheduleList, target: _Target) -> dict[str, Any]:
        wid = None if args.workflow_id is None else self._workflow(call, args.workflow_id)[0]["id"]
        page = self._schedule_service(call).page(call.tenant, wid, 100, None)
        readable = {w["id"] for w in self._workflows(call).list(call.tenant, "all")}
        return {**page, "items": [s for s in page["items"] if s["workflow_id"] in readable]}

    def _schedule_create(self, call: _Call, args: ScheduleCreate, target: _Target) -> dict[str, Any]:
        decision = self._decide(call, "schedule_create", args)
        wid = target.workflow_id = self._workflow(call, args.workflow_id)[0]["id"]
        self._require_approval(call, "schedule_create", args, decision)
        created, _ = self._schedule_service(call).create(
            call.tenant, wid, name=args.name, cron=args.cron, timezone_name=args.timezone, input=args.input)
        target.schedule_id = created["id"]
        return created

    def _schedule_resume(self, call: _Call, args: ScheduleRef, target: _Target) -> dict[str, Any]:
        schedule = self._schedule(call, args.schedule_id)
        decision = self._decide(call, "schedule_resume", args)
        self._require_approval(call, "schedule_resume", args, decision)
        changed, _ = self._schedule_service(call).update(
            call.tenant, args.schedule_id, {"active": True}, schedule["revision"])
        return changed

    def _schedule_pause(self, call: _Call, args: ScheduleRef, target: _Target) -> dict[str, Any]:
        self._schedule(call, args.schedule_id)
        changed, _ = self._schedule_service(call).update(call.tenant, args.schedule_id, {"active": False}, None)
        return changed

    def _schedule_delete(self, call: _Call, args: ScheduleRef, target: _Target) -> dict[str, Any]:
        self._schedule(call, args.schedule_id)
        self._schedule_service(call).delete(call.tenant, args.schedule_id)
        return {"status": "deleted", "schedule_id": args.schedule_id}


@dataclass
class _Target:
    """What an action acted on, for its audit row (filled in as the action learns it)."""

    workflow_id: str | None
    schedule_id: str | None


Outcome = Literal["denied", "failed"]


def _outcome(exc: Exception) -> Outcome:
    denied = isinstance(exc, Forbidden) or getattr(exc, "code", None) in (APPROVAL_REQUIRED, CHANGED_SINCE_APPROVAL)
    return "denied" if denied or getattr(exc, "status_code", None) == 403 else "failed"


def _code(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    return str(code) if code else f"http_{getattr(exc, 'status_code', 'error')}"


def _detail(exc: DefinitionError) -> str:
    return exc.detail if isinstance(exc.detail, str) else json.dumps(exc.detail, default=str)


def _summary(what: str, reasons: list[str]) -> str:
    text = f"{what} Approval needed because: {'; '.join(reasons)}." if reasons else what
    return text if len(text) <= _MAX_SUMMARY else text[: _MAX_SUMMARY - 1] + "…"


__all__ = [
    "APPROVAL_REQUIRED", "AgentWorkflowService", "CHANGED_SINCE_APPROVAL", "Decision", "GATED_ACTIONS",
    "MANAGEMENT_ACTIONS",
]
