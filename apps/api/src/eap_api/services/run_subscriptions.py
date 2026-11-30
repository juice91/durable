"""Run subscriptions (docs/agents/run-subscriptions.md): the business logic behind routes/run_subscriptions.py and
the MCP control tools.

A subscription wakes the agent of a conversation when a run of a workflow (or of one of its schedules) finishes.
Creating or changing one needs `run` on that agent and `read` on the source; reading needs `read` on the agent and
the workflow. Whoever created it, or last enabled it, is recorded: the worker checks their rights again before each
delivery. Every lookup is tenant-scoped.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from eap_iam import acting_key, key_owner
from sqlalchemy.orm import Session

from eap_api.models import AgentModel, AgentVersionModel
from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.agent_archive import refuse_if_archived
from eap_api.services.errors import Conflict, InvalidInput, NotFound
from eap_api.workflows.models import WorkflowModel
from eap_run_store import RunStore, RunSubscriptionStore, ScheduleStore, SubscriptionExists
from eap_schemas import AgentSpec
from eap_schemas.request_context import RequestContextError, validate_request_context

SUBSCRIPTION_NOT_FOUND = "Run subscription not found"
MAX_LIMIT = 200


def _utc(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def subscription_json(row: dict[str, Any], workflow_name: str | None) -> dict[str, Any]:
    return {
        "id": row["id"], "conversation_id": row["conversation_id"], "agent_id": row["agent_id"],
        "source": {"workflow_id": row["workflow_id"], "schedule_id": row["schedule_id"]},
        "workflow_name": workflow_name, "on": row["on"], "enabled": row["enabled"],
        "disabled_reason": row["disabled_reason"], "created_by": row["created_by"],
        "created_at": _utc(row["created_at"]), "updated_at": _utc(row["updated_at"]),
    }


def delivery_json(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, **{k: _utc(row[k]) for k in ("source_finished_at", "started_at", "created_at")}}


def creator_of(access: Access | None) -> dict[str, Any]:
    """Who a subscription is recorded as created by, and who is checked again before each delivery: a person's
    subject (a personal key and a run acting for a person count as that person) and a key's id (a run a key started
    counts as that key). No roles: they are asked for at delivery (run_subscription_authorization)."""
    if access is None:
        raise ValueError("a subscription needs a caller")
    principal = access.principal
    key_id = acting_key(principal)
    if principal.kind == "user":
        person: str | None = principal.subject
    elif key_id is not None:
        person = key_owner(principal)
    else:
        person = principal.on_behalf_of
    return {
        "created_by": f"{principal.kind}:{principal.subject}",
        "creator_kind": "user" if person else "api_key" if key_id is not None else principal.kind,
        "creator_subject": person or key_id or principal.subject,
        "creator_key_id": key_id,
    }


class RunSubscriptionService(AccessBound):
    def __init__(
        self, db: Session, store: RunSubscriptionStore, run_store: RunStore, schedules: ScheduleStore,
        access: Access | None = None,
    ) -> None:
        self._db = db
        self._store = store
        self._runs = run_store
        self._schedules = schedules
        self._access = access  # None: no caller to check (see eap_api.services.access)

    # ------------------------------------------------------------------------------- checks

    def _names(self, tenant_id: str, ids: set[str]) -> dict[str, str]:
        if not ids:
            return {}
        rows = self._db.query(WorkflowModel.id, WorkflowModel.name).filter(
            WorkflowModel.tenant_id == tenant_id, WorkflowModel.id.in_(ids)).all()
        return {i: n for i, n in rows}

    def _json(self, row: dict[str, Any]) -> dict[str, Any]:
        return subscription_json(row, self._names(row["tenant_id"], {row["workflow_id"]}).get(row["workflow_id"]))

    def _source(self, tenant_id: str, workflow_id: str | None, schedule_id: str | None) -> tuple[str, str | None]:
        """(workflow id, schedule id) of a source the caller may read."""
        if schedule_id is not None:
            acl.require(self._access, "read", "schedule", schedule_id)
            schedule = self._schedules.get(tenant_id, schedule_id)
            if schedule is None:
                raise NotFound("Schedule not found")
            workflow_id = schedule["workflow_id"]
        assert workflow_id is not None  # the request body names exactly one of the two
        acl.require(self._access, "read", "workflow", workflow_id)
        if workflow_id not in self._names(tenant_id, {workflow_id}):
            raise NotFound("Workflow not found")
        return workflow_id, schedule_id

    def _wakeable(self, tenant_id: str, agent_id: str) -> None:
        """The agent can be started by a delivery: it exists, is not archived, has a published version, and that
        version needs no request context (nobody would supply it)."""
        agent = self._db.query(AgentModel).filter(AgentModel.id == agent_id, AgentModel.tenant_id == tenant_id).first()
        if agent is None:
            raise NotFound("Agent not found")
        refuse_if_archived(agent)
        version = (self._db.query(AgentVersionModel)
                   .filter(AgentVersionModel.agent_id == agent_id, AgentVersionModel.tenant_id == tenant_id)
                   .order_by(AgentVersionModel.version.desc()).first())
        if version is None:
            raise Conflict("The agent has no published version", code="agent_not_published")
        try:
            validate_request_context(AgentSpec.model_validate(version.spec).context_fields, None)
        except RequestContextError:
            raise InvalidInput(
                "The agent requires request context, which a run subscription cannot supply",
                code="agent_requires_request_context",
            ) from None

    def _require(self, tenant_id: str, subscription_id: str) -> dict[str, Any]:
        """The subscription, or NotFound when there is none or the caller may not read its agent or workflow."""
        row = self._store.get(tenant_id, subscription_id)
        if row is None or row["source_run_id"] is not None:  # a child's subscription is the platform's own
            raise NotFound(SUBSCRIPTION_NOT_FOUND)
        if self._access is not None and not (
            self._access.allowed("read", "agent", row["agent_id"])
            and self._access.allowed("read", "workflow", row["workflow_id"])
        ):
            raise NotFound(SUBSCRIPTION_NOT_FOUND)
        return row

    # ------------------------------------------------------------------------------- reads

    def list(
        self, tenant_id: str, *, conversation_id: str | None = None, agent_id: str | None = None,
        workflow_id: str | None = None, limit: int = 100,
    ) -> dict[str, Any]:
        rows = self._store.list(
            tenant_id, conversation_id=conversation_id, agent_id=agent_id, workflow_id=workflow_id,
            agent_ids=acl.sql_ids(acl.visible(self._access, "agent")),
            workflow_ids=acl.sql_ids(acl.visible(self._access, "workflow")), limit=max(1, min(limit, MAX_LIMIT)),
        )
        names = self._names(tenant_id, {r["workflow_id"] for r in rows})
        return {"items": [subscription_json(r, names.get(r["workflow_id"])) for r in rows]}

    def get(self, tenant_id: str, subscription_id: str) -> dict[str, Any]:
        return self._json(self._require(tenant_id, subscription_id))

    def deliveries(self, tenant_id: str, subscription_id: str, limit: int = 100) -> dict[str, Any]:
        self._require(tenant_id, subscription_id)
        rows = self._store.deliveries(
            tenant_id, subscription_id=subscription_id, limit=max(1, min(limit, MAX_LIMIT))
        )
        return {"items": [delivery_json(r) for r in rows]}

    # ------------------------------------------------------------------------------- writes

    def create(
        self, tenant_id: str, *, conversation_id: str, workflow_id: str | None, schedule_id: str | None,
        on: list[str], enabled: bool,
    ) -> dict[str, Any]:
        conversation = self._runs.get_conversation(tenant_id, conversation_id)
        if conversation is None:
            raise NotFound("Conversation not found")
        agent_id = str(conversation["agent_id"])
        acl.require(self._access, "run", "agent", agent_id)
        workflow_id, schedule_id = self._source(tenant_id, workflow_id, schedule_id)
        self._wakeable(tenant_id, agent_id)
        try:
            row = self._store.create(
                tenant_id, conversation_id=conversation_id, agent_id=agent_id, workflow_id=workflow_id,
                schedule_id=schedule_id, on=on, enabled=enabled, **creator_of(self._access),
            )
        except SubscriptionExists:
            raise Conflict(
                "The conversation already subscribes to this source", code="subscription_exists"
            ) from None
        return self._json(row)

    def update(
        self, tenant_id: str, subscription_id: str, *, on: list[str] | None, enabled: bool | None
    ) -> dict[str, Any]:
        current = self._require(tenant_id, subscription_id)
        acl.require(self._access, "run", "agent", current["agent_id"])
        creator = None
        if enabled is True:
            # Turning it on is a new authorisation, by the caller, of a target that must work now.
            self._source(tenant_id, current["workflow_id"], current["schedule_id"])
            if self._runs.get_conversation(tenant_id, current["conversation_id"]) is None:
                raise NotFound("Conversation not found")
            self._wakeable(tenant_id, current["agent_id"])
            creator = creator_of(self._access)
        row = self._store.update(tenant_id, subscription_id, on=on, enabled=enabled, creator=creator)
        if row is None:
            raise NotFound(SUBSCRIPTION_NOT_FOUND)
        return self._json(row)

    def delete(self, tenant_id: str, subscription_id: str) -> None:
        current = self._require(tenant_id, subscription_id)
        acl.require(self._access, "run", "agent", current["agent_id"])
        if not self._store.delete(tenant_id, subscription_id):
            raise NotFound(SUBSCRIPTION_NOT_FOUND)
