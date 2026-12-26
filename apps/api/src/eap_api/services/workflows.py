"""Workflow definitions: drafts, immutable published versions, archive, output-schema lookups.

The business logic behind routes/workflows.py. The service owns one database session (constructor-injected)
and answers with plain dicts. A write that is guarded by a revision takes the revision the caller read
(`expected_revision`, None for no comparison) and refuses a stale one with `Conflict(current=...)`.
Refusals of the shared definition operations stay `DefinitionError` (eap_run_store), whose body is what the
API has always answered.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from eap_api import model_discovery
from eap_api.models import AgentModel
from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.agent_grants import AgentGrantService, PublishGrants
from eap_api.services.agents import AgentService
from eap_api.services.kb_originals_guard import originals_card, require_originals
from eap_api.services.errors import Conflict, NotFound
from eap_api.services.publish_agents import content_hash
from eap_api.workflows.models import WorkflowModel, WorkflowVersionModel
from eap_run_store import AuditStore
from eap_run_store.mcp_publish import McpListings
from eap_run_store.definition_errors import refuse
from eap_run_store.definitions import (
    Published,
    WorkflowArchiveFacts,
    publish_workflow,
    restore_workflow_version,
    set_workflow_archived,
    workflow_archive_facts,
)
from eap_run_store.revisions import RevisionMismatch, bump_row
from eap_run_store.sub_workflows import referenced_workflow_ids
from eap_run_store.workflow_checks import (  # noqa: F401 - re-exported: the API's users and tests import them from here
    CAP_BOUNDS,
    LOOP_ITERATIONS_ENV,
    RUN_CONCURRENCY_ENV,
    STEP_EXECUTIONS_ENV,
    WARNING_LOOP_AGENT_APPROVALS,
    WARNING_TEXT_OUTPUT_REF,
    WARNING_UNLISTED_OUTPUT_FIELD,
    WARNING_UNPINNED_OUTPUT_REF,
    RefProblem,
    _agent_version,
    _env_cap,
    agent_step_cost_cap_warnings,
    agents_to_publish,
    check_workflow_configuration,
    judge_cost_cap_warnings,
    judge_model_problems,
    loop_agent_approval_warnings,
    loop_limit_problems,
    output_fields,
    output_ref_checks,
    output_ref_problem,
    output_schema_of,
    unpublished_agent_drafts,
)
from eap_run_store.workflow_checks import reference_problems as _reference_problems
from eap_schemas.architect import RESERVED_AGENT_IDS, slugify
from eap_schemas.workflows import WorkflowSpec

Versioned = tuple[dict[str, Any], int]  # (the resource as a read returns it, its revision)


def workflow_json(workflow: WorkflowModel, latest_version: int | None) -> dict[str, Any]:
    return {
        "id": str(workflow.id),
        "name": workflow.name,
        "draft_spec": workflow.draft_spec,
        "latest_version": latest_version,
        "archived": bool(workflow.archived),
        "archived_at": workflow.archived_at.isoformat() if workflow.archived_at else None,
        "revision": workflow.revision,
    }


def _version_json(version: dict[str, Any]) -> dict[str, Any]:
    """A version row as the shared definition operations return it."""
    return {
        "workflow_id": str(version["workflow_id"]),
        "version": version["version"],
        "spec": version["spec"],
        "spec_hash": version["spec_hash"],
        "created_at": version["created_at"].isoformat(),
        "created_by": version["created_by"],
        "published_by": version.get("published_by"),
        "created_via": version["created_via"],
    }


def _version_row_json(version: WorkflowVersionModel) -> dict[str, Any]:
    return {
        "workflow_id": str(version.workflow_id),
        "version": version.version,
        "spec": version.spec,
        "spec_hash": version.spec_hash,
        "created_at": version.created_at.isoformat(),
        "created_by": version.created_by,
        "published_by": version.published_by,
        "created_via": version.created_via,
    }


def stale_revision(expected: int | None, current: Callable[[], Versioned]) -> Conflict:
    """The refusal of a write whose `If-Match` revision is not the row's current one."""
    body, revision = current()
    return Conflict(
        f"this resource changed since you read it (revision {revision}, you sent {expected}); "
        "re-read it or send the current ETag to overwrite",
        code="revision_mismatch",
        current=body,
        current_revision=revision,
    )


class WorkflowService(AccessBound):
    def __init__(
        self, session: Session, access: Access | None = None,
        mcp_listing: Callable[[str, Any], McpListings] | None = None,
    ) -> None:
        self._db = session
        self._access = access  # None: no caller to check (see eap_api.services.access)
        self._mcp_listing = mcp_listing  # None: a spec with `mcp_tool` steps cannot be published through this one

    def mcp_listings(self, tenant_id: str, spec: Any) -> McpListings:
        """What the servers of the spec's `mcp_tool` steps list now: what a publish of it needs. Network I/O, so it is
        asked before any row is locked."""
        return {} if self._mcp_listing is None else self._mcp_listing(tenant_id, spec)

    def _require(self, action: str, workflow_id: str | None) -> None:
        acl.require(self._access, action, "workflow", None if workflow_id is None else str(workflow_id))

    def _require_children(self, spec: Any) -> None:
        """Publishing a spec that runs other workflows needs `run` on each (docs/iam.md, "Sub-workflows")."""
        for child_id in referenced_workflow_ids(spec):
            self._require("run", child_id)

    # ----------------------------------------------------------------------------- helpers

    def _get(self, tenant_id: str, workflow_id: str) -> WorkflowModel:
        workflow = (
            self._db.query(WorkflowModel)
            .filter(WorkflowModel.id == str(workflow_id), WorkflowModel.tenant_id == tenant_id)
            .first()
        )
        if workflow is None:
            raise refuse(404, "Workflow not found")
        return workflow

    def _latest_version(self, workflow: WorkflowModel) -> int | None:
        return (
            self._db.query(func.max(WorkflowVersionModel.version))
            .filter(
                WorkflowVersionModel.workflow_id == workflow.id,
                WorkflowVersionModel.tenant_id == workflow.tenant_id,
            )
            .scalar()
        )

    def _run_op(self, op: Callable[[Any], Any]) -> Any:
        """One shared definition operation in this transaction: commit on success, roll back on a refusal."""
        try:
            result = op(self._db.connection())
        except BaseException:
            self._db.rollback()
            raise
        self._db.commit()
        return result

    def reference_problems(self, spec: WorkflowSpec, tenant_id: str, *, lock: bool = False) -> list[str]:
        """What a spec points at that this tenant cannot run (see eap_run_store.workflow_checks)."""
        return _reference_problems(self._db.connection(), spec, tenant_id, lock=lock)

    # ------------------------------------------------------------------------------- drafts

    def create(self, tenant_id: str, spec: WorkflowSpec) -> Versioned:
        self._require("create", None)
        workflow = WorkflowModel(tenant_id=tenant_id, name=spec.name, draft_spec=spec.model_dump(mode="json"))
        self._db.add(workflow)
        self._db.commit()
        self._db.refresh(workflow)
        acl.register(self._access, "workflow", str(workflow.id))  # before the response: the creator owns what it made
        return workflow_json(workflow, None), workflow.revision

    def list(self, tenant_id: str, archived: str = "false") -> list[dict[str, Any]]:
        """Oldest first: the active ones, or `archived` "true" the archived only, "all" both."""
        query = self._db.query(WorkflowModel).filter(WorkflowModel.tenant_id == tenant_id)
        if archived != "all":
            query = query.filter(WorkflowModel.archived.is_(archived == "true"))
        workflows = query.order_by(WorkflowModel.created_at, WorkflowModel.id).all()
        shown = set(acl.keep(acl.visible(self._access, "workflow"), [str(w.id) for w in workflows]))  # one engine call
        workflows = [w for w in workflows if str(w.id) in shown]
        return [workflow_json(w, self._latest_version(w)) for w in workflows]

    def get(self, tenant_id: str, workflow_id: str) -> Versioned:
        self._require("read", workflow_id)
        workflow = self._get(tenant_id, workflow_id)
        return workflow_json(workflow, self._latest_version(workflow)), workflow.revision

    def ensure_slug(self, tenant_id: str, workflow_id: str) -> str:
        """The workflow's slug, giving it a free one when it has none: the Architect names a definition by it."""
        self._require("edit", workflow_id)
        workflow = self._get(tenant_id, workflow_id)
        if workflow.slug is not None:
            return workflow.slug
        base = slugify(workflow.name, "workflow")
        for n in range(1, 100):
            candidate = base if n == 1 else f"{base[:47 - len(str(n))].rstrip('-')}-{n}"
            taken = self._db.query(WorkflowModel.id).filter(
                WorkflowModel.tenant_id == tenant_id, WorkflowModel.slug == candidate).first()
            if taken is None and candidate not in RESERVED_AGENT_IDS:
                workflow.slug = candidate
                try:
                    self._db.commit()
                except IntegrityError:
                    self._db.rollback()
                    break
                return candidate
        raise Conflict("could not give the workflow an id; try again", code="id_conflict")

    def replace_draft(
        self, tenant_id: str, workflow_id: str, spec: WorkflowSpec, expected_revision: int | None
    ) -> Versioned:
        self._require("edit", workflow_id)
        workflow = self._get(tenant_id, workflow_id)

        def current() -> Versioned:
            self._db.refresh(workflow)
            return workflow_json(workflow, self._latest_version(workflow)), workflow.revision

        if expected_revision is not None and workflow.revision != expected_revision:
            raise stale_revision(expected_revision, current)
        try:
            bump_row(self._db, workflow, expected_revision)
            workflow.name = spec.name
            workflow.draft_spec = spec.model_dump(mode="json")
            self._db.commit()
        except RevisionMismatch:
            self._db.rollback()
            raise stale_revision(expected_revision, current) from None
        self._db.refresh(workflow)
        return workflow_json(workflow, self._latest_version(workflow)), workflow.revision

    # ----------------------------------------------------------------------------- versions

    def _grants(self) -> AgentGrantService:
        return AgentGrantService(self._db, self._access, AuditStore(self._db.get_bind()) if self._access is not None else None)

    def publish_grants(self, tenant_id: str, workflow_id: str) -> dict[str, Any]:
        """What publishing the draft would newly grant (the publish card's line), and whether the caller may approve it."""
        self._require("publish", workflow_id)
        plan = self._grants().plan("workflow", str(workflow_id), self._get(tenant_id, workflow_id).draft_spec)
        card = (plan or PublishGrants("workflow", str(workflow_id))).to_json()
        draft = self._get(tenant_id, workflow_id).draft_spec
        return originals_card(self._access, self._db.get_bind(), tenant_id, [draft], card)

    def access_grants(self) -> AgentGrantService:
        return self._grants()

    def access_status(self, tenant_id: str, workflow_id: str) -> dict[str, Any]:
        """The Access section: what this workflow is authorised to use (docs/iam.md, "Agent and workflow grants")."""
        self._require("read", workflow_id)
        workflow = self._get(tenant_id, workflow_id)
        latest = (
            self._db.query(WorkflowVersionModel)
            .filter(WorkflowVersionModel.workflow_id == workflow.id, WorkflowVersionModel.tenant_id == tenant_id)
            .order_by(WorkflowVersionModel.version.desc()).first()
        )
        return self._grants().status("workflow", str(workflow_id), None if latest is None else latest.spec)

    def publish_check(self, tenant_id: str, workflow_id: str) -> dict[str, Any]:
        """What a publish of the draft would meet among its agent steps: the agents with no published version (what
        `publish_agents` publishes, in order) and the published ones whose newer draft stays a draft."""
        self._require("publish", workflow_id)
        draft = self._get(tenant_id, workflow_id).draft_spec
        try:
            spec = WorkflowSpec.model_validate(draft)
        except ValidationError:
            return {"unpublished_agents": [], "unpublished_agent_drafts": []}  # the publish names what is wrong
        conn = self._db.connection()
        return {
            "unpublished_agents": agents_to_publish(conn, spec, tenant_id),
            "unpublished_agent_drafts": unpublished_agent_drafts(conn, spec, tenant_id),
        }

    def publish(
        self, tenant_id: str, user_id: str, workflow_id: str, *, expected_revision: int | None = None,
        created_via: str | None = None, publish_agents: bool = False,
        expected_agents: Mapping[str, str] | None = None, run_id: str | None = None, reason: str | None = None,
        expected_draft_hash: str | None = None,
    ) -> Versioned:
        """Publish the draft. `expected_revision`: only the draft at that revision (a person approved exactly it);
        `created_via`: who made the version beyond `user_id` (an agent's run). `publish_agents`: publish, in the same
        transaction, the draft of every agent a step runs that has no published version, each as the caller's own
        agent publish (AgentService.publish_in). `expected_agents`: `{agent_id: content_hash(draft)}`, exactly the
        agents and drafts to publish (an approval named them); anything else publishes nothing. `run_id` and `reason`
        go on each agent's audit row. `expected_draft_hash` (`definitions.binding_hash`): only the workflow draft an
        approval card showed; another is refused, 409 `changed_since_approval`."""
        self._require("publish", workflow_id)
        draft = self._get(tenant_id, workflow_id).draft_spec
        originals = require_originals(self._access, self._db.get_bind(), tenant_id, draft)
        tool_calling = model_discovery.tool_calling_reports() if publish_agents else None  # before any row is locked
        listings = self.mcp_listings(tenant_id, draft)
        result, applied = self._run_op(lambda conn: self.publish_in(
            conn, tenant_id, user_id, workflow_id, created_via=created_via, publish_agents=publish_agents,
            tool_calling=tool_calling, mcp_listings=listings, originals_allowed=originals,
            expected_revision=expected_revision, expected_agents=expected_agents, run_id=run_id, reason=reason,
            expected_draft_hash=expected_draft_hash))
        grants = self._grants()
        for plan, reason_text in applied:
            grants.apply(plan, reason_text)
        body = {**_version_json(result.version), "warnings": result.warnings}
        if publish_agents:
            body["published_agents"] = list(result.published_agents)
            body["unpublished_agent_drafts"] = list(result.agent_drafts)
        return body, result.revision

    def publish_in(
        self, conn: Any, tenant_id: str, user_id: str, workflow_id: str, *, created_via: str | None = None,
        publish_agents: bool = False, tool_calling: Any = None, mcp_listings: McpListings | None = None,
        originals_allowed: Collection[str] = (), expected_revision: int | None = None,
        expected_agents: Mapping[str, str] | None = None, run_id: str | None = None, reason: str | None = None,
        expected_draft_hash: str | None = None, right_checked: bool = False,
    ) -> tuple[Published, list[tuple[PublishGrants | None, str]]]:
        """The workflow publish in the caller's transaction `conn`, which this service's session must be in (the
        draft is read through it, so a draft written there is the one published): the same checks as `publish`
        (sub-workflows `run`, newly used servers, secrets and connections an admin approves), the version and, with
        `publish_agents`, the agents' versions. `mcp_listings`, `tool_calling` and `originals_allowed` are what
        `publish` asks before locking a row. `right_checked`: the caller has checked the right to publish (a row it is
        creating has no ownership tuples yet). Returns the result and the grants to write once the caller has
        committed: `[(plan, reason)]`, the agents' first. A refusal leaves the caller to roll back."""
        if not right_checked:
            self._require("publish", workflow_id)
        draft = self._get(tenant_id, workflow_id).draft_spec
        self._require_children(draft)
        grants = self._grants()
        plan = grants.plan("workflow", str(workflow_id), draft)
        grants.require_approvable(plan)  # newly used secrets: an admin approves, and approving grants them

        changed = Conflict("an agent draft changed while it was being published", code="changed_since_approval")

        def unchanged() -> None:
            if expected_revision is None:
                return
            current = conn.execute(
                select(WorkflowModel.revision)
                .where(WorkflowModel.id == str(workflow_id), WorkflowModel.tenant_id == tenant_id)
            ).scalar_one_or_none()
            if current != expected_revision:
                raise Conflict("the draft changed while it was being published", code="changed_since_approval")

        agents = AgentService(self._db, self._access)
        agent_grants: list[tuple[PublishGrants | None, int]] = []

        def with_agent(conn: Any, agent_id: str, marker: str) -> Published:
            if expected_agents is not None:  # the row is locked: this is the draft that would be published
                locked = conn.execute(select(AgentModel.draft_spec).where(
                    AgentModel.id == agent_id, AgentModel.tenant_id == tenant_id)).scalar_one_or_none()
                if expected_agents.get(agent_id) != content_hash(locked):
                    raise changed
            published, agent_plan = agents.publish_in(
                conn, tenant_id, user_id, agent_id, created_via=marker, tool_calling=tool_calling, run_id=run_id,
                reason=reason)
            agent_grants.append((agent_plan, published.version["version"]))
            return published

        done = publish_workflow(
            conn, tenant_id, str(workflow_id), created_by=user_id, created_via=created_via,
            after_lock=unchanged, publish_agent=with_agent if publish_agents else None,
            mcp_listings=mcp_listings, originals_allowed=originals_allowed,
            expected_drafts=None if expected_draft_hash is None else {str(workflow_id): expected_draft_hash})
        # an expected agent that someone else published meanwhile was not published as approved either
        if expected_agents is not None and {a["agent_id"] for a in done.published_agents} != set(expected_agents):
            raise changed
        applied = [(agent_plan, f"published version {version}") for agent_plan, version in agent_grants]
        applied.append((plan, f"published version {done.version['version']}"))
        return done, applied

    def restore(
        self, tenant_id: str, user_id: str, workflow_id: str, version_num: int, *, discard_draft: bool = False
    ) -> Versioned:
        self._require("publish", workflow_id)  # a restore publishes a new version
        grants = self._grants()
        old = (
            self._db.query(WorkflowVersionModel)
            .filter(WorkflowVersionModel.workflow_id == str(workflow_id), WorkflowVersionModel.tenant_id == tenant_id,
                    WorkflowVersionModel.version == version_num).first()
        )
        self._require_children(None if old is None else old.spec)
        originals = require_originals(
            self._access, self._db.get_bind(), tenant_id, None if old is None else old.spec)
        plan = grants.plan("workflow", str(workflow_id), None if old is None else old.spec)
        grants.require_approvable(plan)
        listings = self.mcp_listings(tenant_id, None if old is None else old.spec)
        result = self._run_op(
            lambda conn: restore_workflow_version(
                conn, tenant_id, str(workflow_id), version_num, created_by=user_id, discard_draft=discard_draft,
                mcp_listings=listings, originals_allowed=originals,
            )
        )
        grants.apply(plan, f"restored version {version_num} as version {result.version['version']}")
        return (
            {**_version_json(result.version), "restored_from": version_num, "warnings": result.warnings},
            result.revision,
        )

    def archive(self, tenant_id: str, workflow_id: str, archived: bool, force: bool = False) -> Versioned:
        self._require("archive", workflow_id)
        result = self._run_op(
            lambda conn: set_workflow_archived(conn, tenant_id, str(workflow_id), archived, force=force)
        )
        workflow = self._get(tenant_id, workflow_id)
        self._db.refresh(workflow)
        body = {**workflow_json(workflow, self._latest_version(workflow)), "paused_schedules": list(result.paused_schedules)}
        return body, workflow.revision

    def archive_view(self, tenant_id: str, workflow_id: str) -> WorkflowArchiveFacts:
        """What archiving the workflow would touch, for a card about it (`read`; 404 unknown): the schedules it would
        pause, the runs that would refuse it and the workflows that call it."""
        self._require("read", workflow_id)
        facts = workflow_archive_facts(self._db.connection(), tenant_id, str(workflow_id))
        if facts is None:
            raise NotFound("Workflow not found")
        return facts

    def list_versions(self, tenant_id: str, workflow_id: str) -> list[dict[str, Any]]:
        """Published versions, newest first."""
        self._require("read", workflow_id)
        workflow = self._get(tenant_id, workflow_id)
        versions = (
            self._db.query(WorkflowVersionModel)
            .filter(WorkflowVersionModel.workflow_id == workflow.id, WorkflowVersionModel.tenant_id == tenant_id)
            .order_by(WorkflowVersionModel.version.desc())
            .all()
        )
        return [_version_row_json(v) for v in versions]

    def get_version(self, tenant_id: str, workflow_id: str, version_num: int) -> dict[str, Any]:
        self._require("read", workflow_id)
        workflow = self._get(tenant_id, workflow_id)
        version = (
            self._db.query(WorkflowVersionModel)
            .filter(
                WorkflowVersionModel.workflow_id == workflow.id,
                WorkflowVersionModel.tenant_id == tenant_id,
                WorkflowVersionModel.version == version_num,
            )
            .first()
        )
        if version is None:
            raise refuse(404, "Version not found")
        return _version_row_json(version)

    def agent_output_schema(self, tenant_id: str, agent_id: str, version: int | None) -> dict[str, Any]:
        """The output schema an agent step would read: the pinned `version`, else the latest published one."""
        acl.require(self._access, "read", "agent", str(agent_id))
        agent = (
            self._db.query(AgentModel)
            .filter(AgentModel.id == str(agent_id), AgentModel.tenant_id == tenant_id)
            .first()
        )
        if agent is None or agent.archived:
            raise refuse(404, "Agent not found")
        row = _agent_version(self._db.connection(), tenant_id, str(agent_id), version)
        if row is None:
            raise refuse(404, "Version not found")
        schema = output_schema_of(row.spec)
        return {
            "agent_id": str(agent_id),
            "version": row.version,
            "pinned": version is not None,
            "structured": schema is not None,
            "json_schema": schema,
            "fields": output_fields(schema) if schema is not None else [],
        }
