"""Publish, restore and archive of agents and workflows: ONE implementation.

The API routes (eap_api.routes, routes/workflows.py) and the Architect's gated tools
(eap_worker.architect_tools) both call these functions, so what a person can do from Studio and what
the Architect can do after an approval cannot drift apart.

Contract of every function:

- It takes a SQLAlchemy `Connection` (a Session's `connection()`, or `engine.begin()` in a tool),
  the `tenant_id` and the row id, and never commits or rolls back: the caller owns the transaction
  (an exception leaves nothing written once the caller rolls back).
- The definition row is locked first with FOR NO KEY UPDATE (it conflicts with itself, so publish,
  restore and archive run one after the other, but not with the KEY SHARE locks foreign-key checks
  take, so inserts that reference the row are not blocked). A workflow publish or restore then locks
  the agents its steps run FOR SHARE in id order (see workflow_checks.reference_problems), so an
  archive of one of them (FOR NO KEY UPDATE) waits for the publish.
- Another tenant's row reads exactly like a missing one (`DefinitionNotFound`).
- A refusal is a typed `DefinitionError` (eap_run_store.definition_errors) carrying the status and
  body the API has always answered with.
- `created_via` (`architect:<run_id>` or `architect-page`, else None) is stored on the new version. An agent
  published together with a workflow carries `workflow:<workflow_id>`, after the publisher's marker if any.
- `after_lock`, when given, runs once the row lock is held and the archived check passed; the API's
  race tests use it to pause a request inside the lock.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError
from sqlalchemy import text, update
from sqlalchemy.engine import Connection, Row
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.sql.expression import TableClause

from eap_run_store.agent_checks import (
    ToolCallingReport,
    check_publishable,
    draft_hash,
    agent_connection_warnings,
    publish_warnings,
    validate_stored_draft,
)
from eap_run_store.external_access import on_workflow_published
from eap_run_store.external_access import on_workflow_published
from eap_run_store.definition_tables import AGENTS, WORKFLOWS
from eap_run_store.definition_errors import (
    AGENT_ARCHIVED,
    BUILTIN_AGENT,
    RUNS_ACTIVE,
    DefinitionBadRequest,
    DefinitionConflict,
    DefinitionError,
    DefinitionInvalid,
    DefinitionNotFound,
)
from eap_run_store.mcp_publish import McpListings, listing_problems, pins_of, with_pins, without_pins
from eap_run_store.schedules import WorkflowScheduleModel
from eap_run_store.sub_workflows import referenced_workflow_ids
from eap_run_store.workflow_checks import (
    originals_targets,
    agent_step_cost_cap_warnings,
    agent_step_ids,
    agents_to_publish,
    atproto_put_without_read_warnings,
    connection_warnings,
    judge_cost_cap_warnings,
    mcp_side_effect_warnings,
    loop_agent_approval_warnings,
    optional_input_ref_warnings,
    output_ref_checks,
    reference_problems,
    step_id_convention_warnings,
    unpublished_agent_drafts,
    unpublished_agents,
    unsafe_tool_warnings,
)
from eap_schemas import AgentSpec, canonical_spec_hash
from eap_schemas.workflows import WorkflowSpec, canonical_workflow_hash

AGENT_NOT_PUBLISHED = "agent_not_published"
# A publish an approval card was shown for (`expected_drafts`): the draft it published is not the one the card showed.
CHANGED_SINCE_APPROVAL = "changed_since_approval"
CHANGED_SINCE_APPROVAL_MESSAGE = (
    "what was approved changed after the approval card was shown; call again to ask for the new one"
)
WORKFLOW_ARCHIVED = "Workflow is archived; unarchive it to publish or restore versions"


@dataclass(frozen=True)
class Published:
    """The new version row (`agent_id` or `workflow_id`, `version`, `spec`, `spec_hash`, `created_at`
    as a datetime, `created_by`, `created_via`, and `restored_from` for an agent restore) and the
    publish warnings `[{code, path, message}]`."""

    version: dict[str, Any]
    warnings: list[dict[str, str]]
    revision: int = 0  # the definition row's revision after the write (the ETag the API answers with)
    # A workflow publish that also publishes agents (`publish_agent`): the agents it published
    # `[{agent_id, slug, name, version, warnings}]`, and the published agents whose newer draft it left alone
    # `[{agent_id, slug, name, published_version}]`.
    published_agents: tuple[dict[str, Any], ...] = ()
    agent_drafts: tuple[dict[str, Any], ...] = ()


# Publishes one agent in the transaction of the workflow publish that asked for it: `(conn, agent_id, created_via)`.
# The caller's own agent publish (its authorisation and checks around `publish_agent`).
AgentPublisher = Callable[[Connection, str, str], "Published"]


def with_workflow_marker(created_via: str | None, workflow_id: str) -> str:
    """`created_via` of an agent version published together with a workflow."""
    marker = f"workflow:{workflow_id}"
    return marker if created_via is None else f"{created_via}:{marker}"


@dataclass(frozen=True)
class ArchiveResult:
    """The row after an archive or unarchive; `changed` is False for an idempotent repeat, and
    `paused_schedules` lists the schedule ids a workflow archive switched off."""

    id: str
    name: str
    archived: bool
    builtin: bool
    changed: bool
    paused_schedules: tuple[str, ...] = ()
    revision: int = 0  # the row's revision after the call (unchanged for an idempotent repeat)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dump(spec: Any) -> str:
    return json.dumps(spec if isinstance(spec, dict) else spec.model_dump(mode="json"))


def _bump(conn: Connection, table: TableClause, tenant_id: str, row_id: str) -> int:
    """+1 on a definition row's revision (publish changes what GET shows: `latest_version`). The caller
    holds the row lock, so there is no precondition to check."""
    return int(conn.execute(
        update(table).where(table.c.id == str(row_id), table.c.tenant_id == tenant_id)
        .values(revision=table.c.revision + 1).returning(table.c.revision)
    ).scalar_one())


# ---------------------------------------------------------------------------------- the draft a card showed


def binding_hash(draft_spec: Any) -> str:
    """The hash of a stored draft exactly as it is (every field, in canonical JSON): what an approval card of a
    publish binds to. Not `agent_checks.draft_hash`: that one normalises, and is None for a draft that no longer
    validates."""
    return hashlib.sha256(
        json.dumps(draft_spec, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def draft_binding(
    conn: Connection, tenant_id: str, kind: str, definition_id: str, *, with_agents: bool = False, lock: bool = False
) -> dict[str, str]:
    """`{definition id: binding_hash(draft)}` of what publishing the draft of `kind` ("agent" | "workflow") publishes
    now: the definition itself and, with `with_agents`, every agent draft the workflow's publish publishes with it.
    Empty when the definition or its draft is not there. `lock`: hold the rows (FOR NO KEY UPDATE, the workflow
    first and its agents in id order, as a publish takes them) until the caller's transaction ends, so a card's
    facts, read in that transaction next, come from the state the binding hashes."""
    if kind == "agent":
        one = (
            "SELECT draft_spec FROM agents WHERE id = :id AND tenant_id = :t FOR NO KEY UPDATE" if lock
            else "SELECT draft_spec FROM agents WHERE id = :id AND tenant_id = :t"
        )
    else:
        one = (
            "SELECT draft_spec FROM workflows WHERE id = :id AND tenant_id = :t FOR NO KEY UPDATE" if lock
            else "SELECT draft_spec FROM workflows WHERE id = :id AND tenant_id = :t"
        )
    draft = conn.execute(text(one), {"id": str(definition_id), "t": tenant_id}).scalar()
    if draft is None:
        return {}
    bound = {str(definition_id): binding_hash(draft)}
    if kind == "workflow" and with_agents:
        try:
            spec = WorkflowSpec.model_validate(draft)
        except ValidationError:
            return bound  # the publish is refused
        ids = sorted(a["agent_id"] for a in agents_to_publish(conn, spec, tenant_id))
        if ids:
            many = (
                "SELECT id, draft_spec FROM agents WHERE id = ANY(:ids) AND tenant_id = :t ORDER BY id FOR NO KEY UPDATE"
                if lock else "SELECT id, draft_spec FROM agents WHERE id = ANY(:ids) AND tenant_id = :t ORDER BY id"
            )
            rows = conn.execute(text(many), {"ids": ids, "t": tenant_id}).all()
            bound.update({str(row.id): binding_hash(row.draft_spec) for row in rows if row.draft_spec is not None})
    return bound


def _require_unchanged(
    expected: Mapping[str, str] | None, definition_id: str, draft_spec: Any, label: str, name: str
) -> None:
    """Refuse (409 `changed_since_approval`) a publish whose draft is not the one the card showed. `expected` None:
    nothing was shown (no card), so nothing to hold it to. A draft the card did not list was never shown either."""
    if expected is None:
        return
    if expected.get(str(definition_id)) != binding_hash(draft_spec):
        raise DefinitionConflict(
            f"the draft of {label} {name!r}: {CHANGED_SINCE_APPROVAL_MESSAGE}", code=CHANGED_SINCE_APPROVAL
        )


# ---------------------------------------------------------------------------------------- agents


def lock_agent(conn: Connection, tenant_id: str, agent_id: str) -> Row:
    """The tenant's agent row (id, name, draft_spec, archived, builtin, slug, revision) locked FOR NO KEY
    UPDATE, or DefinitionNotFound."""
    row = conn.execute(
        text(
            "SELECT id, name, draft_spec, archived, builtin, slug, revision FROM agents"
            " WHERE id = :id AND tenant_id = :t FOR NO KEY UPDATE"
        ),
        {"id": str(agent_id), "t": tenant_id},
    ).first()
    if row is None:
        raise DefinitionNotFound("Agent not found")
    return row


def _refuse_if_archived_agent(row: Row) -> None:
    if row.archived:
        raise DefinitionConflict(AGENT_ARCHIVED)


def latest_agent_version(conn: Connection, agent_id: str) -> Row | None:
    return conn.execute(
        text("SELECT version, spec_hash FROM agent_versions WHERE agent_id = :id ORDER BY version DESC LIMIT 1"),
        {"id": str(agent_id)},
    ).first()


def _insert_agent_version(
    conn: Connection, tenant_id: str, agent_id: str, version: int, spec: dict[str, Any], spec_hash: str,
    created_by: str, restored_from: int | None, created_via: str | None,
) -> dict[str, Any]:
    try:
        with conn.begin_nested():
            row = conn.execute(
                text(
                    "INSERT INTO agent_versions (id, agent_id, tenant_id, version, spec, spec_hash, created_at,"
                    " created_by, published_by, restored_from, created_via)"
                    " VALUES (:id, :a, :t, :v, CAST(:spec AS jsonb), :h, :now, :by, :pub, :rf, :via)"
                    " RETURNING agent_id, version, spec, spec_hash, created_at, created_by, published_by,"
                    " restored_from, created_via"
                ),
                {
                    "id": str(uuid.uuid4()), "a": str(agent_id), "t": tenant_id, "v": version, "spec": _dump(spec),
                    "h": spec_hash, "now": _now(), "by": created_by, "pub": created_by, "rf": restored_from,
                    "via": created_via,
                },
            ).mappings().one()
    except IntegrityError:
        raise DefinitionConflict("concurrent publish, retry") from None
    return dict(row)


def publish_agent(
    conn: Connection, tenant_id: str, agent_id: str, *, created_by: str, created_via: str | None = None,
    after_lock: Callable[[], None] | None = None, tool_calling: ToolCallingReport | None = None,
    expected_drafts: Mapping[str, str] | None = None,
) -> Published:
    """Publish the agent's draft as the next version (the checks and warnings of
    agent_checks.check_publishable and publish_warnings). 404 unknown, 409 archived, 400 no draft,
    422 a draft that no longer validates or the platform refuses, 409 when the draft equals the
    latest version or a concurrent publish won the number. `tool_calling` is what the providers report
    about their models, for the warnings; the caller fetches it before this takes its lock. `expected_drafts`
    (`draft_binding`): the draft an approval card showed; a different draft is refused, 409 `changed_since_approval`."""
    # Lock the agent row before reading the draft and the latest version, like restore does: a
    # publish and a restore (which may discard the draft) then run one after the other, so a draft a
    # restore discarded can never be published, and "no changes since latest" is judged on the state
    # the other request committed.
    agent = lock_agent(conn, tenant_id, agent_id)
    _refuse_if_archived_agent(agent)
    if after_lock is not None:
        after_lock()
    if agent.draft_spec is None:
        raise DefinitionBadRequest("Agent has no draft spec")
    _require_unchanged(expected_drafts, str(agent_id), agent.draft_spec, "agent", agent.name)

    latest_version = latest_agent_version(conn, agent_id)
    latest = latest_version.version if latest_version is not None else None

    spec = validate_stored_draft(agent.draft_spec)
    check_publishable(conn, tenant_id, spec, agent_id=agent_id)
    warnings = publish_warnings(spec, tool_calling) + agent_connection_warnings(conn, tenant_id, spec)
    new_hash = canonical_spec_hash(spec)
    if latest_version is not None and latest_version.spec_hash == new_hash:
        raise DefinitionConflict(f"no changes since version {latest}")

    version = _insert_agent_version(
        conn, tenant_id, agent_id, (latest or 0) + 1, spec.model_dump(mode="json"), new_hash, created_by, None,
        created_via,
    )
    return Published(version, warnings, _bump(conn, AGENTS, tenant_id, agent_id))


def restore_agent_version(
    conn: Connection, tenant_id: str, agent_id: str, version_num: int, *, created_by: str,
    created_via: str | None = None, discard_draft: bool = False, after_lock: Callable[[], None] | None = None,
    tool_calling: ToolCallingReport | None = None,
) -> Published:
    """Roll back by publishing version `latest + 1` whose spec equals version `version_num`.

    History is never rewritten. The new version carries `restored_from = version_num` and the same
    `spec_hash`, passes the same checks as a publish under today's policy, and the draft becomes the
    restored spec. 409 when the source already is (or equals) the latest version, when the draft has
    unpublished changes and `discard_draft` is not set, or when a concurrent publish won the number.
    """
    # Locked: a concurrent draft edit cannot slip between the dirty-draft check and the overwrite.
    agent = lock_agent(conn, tenant_id, agent_id)
    _refuse_if_archived_agent(agent)
    if after_lock is not None:
        after_lock()

    source = conn.execute(
        text("SELECT version, spec, spec_hash FROM agent_versions WHERE agent_id = :id AND version = :v"),
        {"id": str(agent_id), "v": version_num},
    ).first()
    if source is None:
        raise DefinitionNotFound("Version not found")

    latest = latest_agent_version(conn, agent_id)
    assert latest is not None  # the source exists
    if latest.version == source.version:
        raise DefinitionConflict(f"version {version_num} is already the latest version")
    if latest.spec_hash == source.spec_hash:
        raise DefinitionConflict(
            f"version {version_num} has the same spec as the latest version {latest.version}"
        )
    if not discard_draft and agent.draft_spec is not None and draft_hash(agent.draft_spec) != latest.spec_hash:
        raise DefinitionConflict(
            f"the draft has unpublished changes since version {latest.version}; publish them, "
            "or restore with discard_draft: true to replace the draft"
        )

    try:
        spec = AgentSpec.model_validate(source.spec)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ())) or "spec"
        raise DefinitionInvalid(
            f"version {version_num} is no longer a valid agent spec ({where}: {first.get('msg')})"
        ) from None
    check_publishable(conn, tenant_id, spec, agent_id=agent_id)

    restored = _insert_agent_version(
        conn, tenant_id, agent_id, latest.version + 1, dict(source.spec), source.spec_hash, created_by,
        source.version, created_via,
    )
    revision = conn.execute(
        text(
            "UPDATE agents SET draft_spec = CAST(:spec AS jsonb), name = :name, updated_at = :now,"
            " revision = revision + 1 WHERE id = :id AND tenant_id = :t RETURNING revision"
        ),
        {"spec": _dump(dict(source.spec)), "name": spec.name, "now": _now(), "id": str(agent_id), "t": tenant_id},
    ).scalar_one()
    warnings = publish_warnings(spec, tool_calling) + agent_connection_warnings(conn, tenant_id, spec)
    return Published(restored, warnings, int(revision))


def referencing_workflows(conn: Connection, tenant_id: str, agent_id: uuid.UUID | str) -> list[dict[str, Any]]:
    """The tenant's non-archived workflows with a published version that runs `agent_id` as an
    agent step, one entry per workflow: `{workflow_id, workflow_name, versions (ascending),
    latest_version}` (`latest_version` is the workflow's newest version, which a run without
    `version` uses). Steps are a flat list (parallel branches name step ids), so a JSONB
    containment test on `spec->'steps'` finds every agent step. One query."""
    needle = json.dumps([{"type": "agent", "agent_id": str(agent_id)}])
    rows = conn.execute(
        text(
            "SELECT w.id, w.name, array_agg(v.version ORDER BY v.version) AS versions,"
            " (SELECT max(lv.version) FROM workflow_versions lv"
            "   WHERE lv.workflow_id = w.id AND lv.tenant_id = w.tenant_id) AS latest"
            " FROM workflows w JOIN workflow_versions v ON v.workflow_id = w.id AND v.tenant_id = w.tenant_id"
            " WHERE w.tenant_id = :t AND w.archived IS NOT TRUE"
            "   AND v.spec -> 'steps' @> CAST(:needle AS jsonb)"
            " GROUP BY w.id, w.name, w.tenant_id ORDER BY w.name, w.id"
        ),
        {"t": tenant_id, "needle": needle},
    ).fetchall()
    return [
        {"workflow_id": str(r.id), "workflow_name": r.name, "versions": list(r.versions), "latest_version": r.latest}
        for r in rows
    ]


def set_agent_archived(
    conn: Connection, tenant_id: str, agent_id: str, archived: bool, *, force: bool = False
) -> ArchiveResult:
    """Archive or unarchive the agent (idempotent). Locked like publish and restore: a publish that
    already holds the row finishes first, and one that starts after sees the new flag. 409
    `builtin_agent` for a built-in agent; 409 with `workflows` when a published version of a
    non-archived workflow runs it as a step, unless `force`."""
    agent = lock_agent(conn, tenant_id, agent_id)
    if archived and agent.builtin:
        raise DefinitionConflict("a built-in agent cannot be archived", code=BUILTIN_AGENT)
    if archived and not agent.archived and not force:
        workflows = referencing_workflows(conn, tenant_id, agent.id)
        if workflows:
            names = ", ".join(w["workflow_name"] for w in workflows[:5]) + (" …" if len(workflows) > 5 else "")
            raise DefinitionConflict(
                f"agent is a step of {len(workflows)} published workflow(s) ({names}); their runs "
                "would be refused. Remove the step, or archive with force=true",
                workflows=workflows,
            )
    changed = bool(agent.archived) != archived
    revision = agent.revision
    if changed:
        revision = conn.execute(
            text(
                "UPDATE agents SET archived = :a, updated_at = :now, revision = revision + 1"
                " WHERE id = :id AND tenant_id = :t RETURNING revision"
            ),
            {"a": archived, "now": _now(), "id": str(agent_id), "t": tenant_id},
        ).scalar_one()
    return ArchiveResult(str(agent.id), agent.name, archived, bool(agent.builtin), changed, revision=int(revision))


# ------------------------------------------------------------------------------------- workflows


def lock_workflow(conn: Connection, tenant_id: str, workflow_id: str) -> Row:
    """The tenant's workflow row (id, name, draft_spec, archived, slug, revision) locked FOR NO KEY UPDATE, or
    DefinitionNotFound."""
    row = conn.execute(
        text(
            "SELECT id, name, draft_spec, archived, slug, revision FROM workflows"
            " WHERE id = :id AND tenant_id = :t FOR NO KEY UPDATE"
        ),
        {"id": str(workflow_id), "t": tenant_id},
    ).first()
    if row is None:
        raise DefinitionNotFound("Workflow not found")
    return row


def latest_workflow_version(conn: Connection, tenant_id: str, workflow_id: str) -> Row | None:
    return conn.execute(
        text(
            "SELECT version, spec, spec_hash FROM workflow_versions WHERE workflow_id = :id AND tenant_id = :t"
            " ORDER BY version DESC LIMIT 1"
        ),
        {"id": str(workflow_id), "t": tenant_id},
    ).first()


def _insert_workflow_version(
    conn: Connection, tenant_id: str, workflow_id: str, version: int, spec: dict[str, Any], spec_hash: str,
    created_by: str, created_via: str | None,
) -> dict[str, Any]:
    try:
        with conn.begin_nested():
            row = conn.execute(
                text(
                    "INSERT INTO workflow_versions (id, workflow_id, tenant_id, version, spec, spec_hash,"
                    " created_at, created_by, published_by, created_via)"
                    " VALUES (:id, :w, :t, :v, CAST(:spec AS jsonb), :h, :now, :by, :pub, :via)"
                    " RETURNING workflow_id, version, spec, spec_hash, created_at, created_by, published_by,"
                    " created_via"
                ),
                {
                    "id": str(uuid.uuid4()), "w": str(workflow_id), "t": tenant_id, "v": version,
                    "spec": _dump(spec), "h": spec_hash, "now": _now(), "by": created_by, "pub": created_by,
                    "via": created_via,
                },
            ).mappings().one()
    except IntegrityError:
        raise DefinitionConflict("concurrent publish, retry") from None
    return dict(row)


_DEADLOCK = "40P01"


def _workflow_problems_and_warnings(
    conn: Connection, tenant_id: str, workflow_id: str, spec: WorkflowSpec, mcp_listings: McpListings | None
) -> tuple[WorkflowSpec, list[dict[str, str]]]:
    """The publish checks (422 naming every problem), then the spec as a version stores it (every `mcp_tool` step
    pinned to what `mcp_listings` holds) and the publish warnings. Locks the workflows and agents the spec runs FOR
    SHARE in id order (see reference_problems)."""
    spec = without_pins(spec)  # a pin an author or an older version left says nothing about this publish
    try:
        problems = reference_problems(conn, spec, tenant_id, lock=True, workflow_id=str(workflow_id))
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) != _DEADLOCK:
            raise
        # Two publishes that reference each other: one of them is refused, so no cycle can be committed.
        raise DefinitionConflict("concurrent publish, retry") from None
    problems += listing_problems(conn, spec, tenant_id, mcp_listings)
    ref_problems, warnings = output_ref_checks(conn, spec, tenant_id)
    problems += ref_problems
    warnings += loop_agent_approval_warnings(conn, spec, tenant_id)
    warnings += judge_cost_cap_warnings(spec)
    warnings += agent_step_cost_cap_warnings(conn, spec, tenant_id)
    warnings += optional_input_ref_warnings(spec)
    warnings += unsafe_tool_warnings(spec)
    warnings += connection_warnings(conn, spec, tenant_id)
    warnings += atproto_put_without_read_warnings(spec)
    warnings += step_id_convention_warnings(spec)
    if problems:
        unpublished = unpublished_agents(conn, spec, tenant_id)
        if unpublished:
            # A draft may name an agent that is still a draft; a published workflow runs the latest published
            # version of each agent, so every one needs a version first.
            raise DefinitionInvalid("; ".join(problems), code=AGENT_NOT_PUBLISHED, agents=unpublished)
        raise DefinitionInvalid("; ".join(problems))
    spec = with_pins(spec, mcp_listings)
    return spec, warnings + mcp_side_effect_warnings(spec)


def _publish_step_agents(
    conn: Connection, tenant_id: str, workflow_id: str, spec: WorkflowSpec, publisher: AgentPublisher,
    created_via: str | None, expected_drafts: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Publish the draft of every agent a step runs that has no published version; a published agent is never
    touched. A refused agent publish is raised naming the agent (`agent`), so nothing of this publish stays."""
    # Every step agent, in id order, FOR NO KEY UPDATE (it covers the FOR SHARE the checks take): an agent publish
    # or archive of one of them then runs before this publish or after it, and "unpublished" is judged once.
    ids = agent_step_ids(spec)
    if ids:
        conn.execute(
            text("SELECT id FROM agents WHERE id = ANY(:ids) AND tenant_id = :t ORDER BY id FOR NO KEY UPDATE"),
            {"ids": ids, "t": tenant_id},
        ).all()
    done: list[dict[str, Any]] = []
    for agent in agents_to_publish(conn, spec, tenant_id):
        if expected_drafts is not None:  # each agent draft the card listed, as it was shown (rows locked above)
            drafted = conn.execute(
                text("SELECT draft_spec FROM agents WHERE id = :id AND tenant_id = :t"),
                {"id": agent["agent_id"], "t": tenant_id},
            ).scalar()
            _require_unchanged(expected_drafts, agent["agent_id"], drafted, "agent", agent["name"])
        try:
            result = publisher(conn, agent["agent_id"], with_workflow_marker(created_via, str(workflow_id)))
        except DefinitionError as exc:
            raise type(exc)(f"agent '{agent['name']}': {exc.detail}", code=exc.code, **{**exc.extra, "agent": agent}) from None
        done.append({**agent, "version": result.version["version"], "warnings": result.warnings})
    return done


ORIGINALS_NOT_ALLOWED = "kb_originals_not_allowed"
# The field of an approval's decision event that names the knowledge bases its approver was checked for.
APPROVED_ORIGINALS = "kb_originals"


def originals_refusal(knowledge_bases: str) -> str:
    return (f"a step runs kb.originals.move on {knowledge_bases}: publishing it needs edit on that knowledge base "
            "and tenant admin")


def _require_originals_allowed(spec: WorkflowSpec, allowed: Collection[str]) -> None:
    """Refused unless the caller was checked for every knowledge base a `kb.originals.move` step names."""
    missing = [kb for kb in originals_targets(spec) if kb not in allowed]
    if missing:
        named = ", ".join(f"knowledge base '{kb}'" for kb in missing)
        raise DefinitionInvalid(originals_refusal(named), code=ORIGINALS_NOT_ALLOWED)


def publish_workflow(
    conn: Connection, tenant_id: str, workflow_id: str, *, created_by: str, created_via: str | None = None,
    after_lock: Callable[[], None] | None = None, publish_agent: AgentPublisher | None = None,
    mcp_listings: McpListings | None = None, expected_drafts: Mapping[str, str] | None = None,
    originals_allowed: Collection[str] = (),
) -> Published:
    """Publish the draft as the next immutable version (409 when it equals the latest one; 409 for an
    archived workflow). `originals_allowed`: the knowledge bases the caller was checked for (`edit`, and tenant
    admin), which every `kb.originals.move` step must be among. The warnings are AC.9 (refs into unpinned or text agents' output), LP.5
    (pinned loop body agents with an approval policy) and LP.16 (`cost_cap_unpriced_model`).

    `publish_agent` (opt-in): first publish, through it and in this transaction, every agent a step runs
    that has no published version; the caller's rollback takes them all back when anything is refused.

    `mcp_listings`: what each server an `mcp_tool` step names listed just before this transaction (see
    `mcp_publish`); the version pins its steps to it.

    `expected_drafts` (`draft_binding`): the drafts an approval card showed, the workflow's and every agent's that
    `publish_agent` publishes with it; any other draft is refused, 409 `changed_since_approval`, and nothing stays."""
    workflow = lock_workflow(conn, tenant_id, workflow_id)
    if workflow.archived:
        raise DefinitionConflict(WORKFLOW_ARCHIVED)
    if after_lock is not None:
        after_lock()
    if workflow.draft_spec is None:
        raise DefinitionBadRequest("Workflow has no draft spec")
    _require_unchanged(expected_drafts, str(workflow_id), workflow.draft_spec, "workflow", workflow.name)
    try:
        spec = WorkflowSpec.model_validate(workflow.draft_spec)
    except ValidationError as exc:
        messages = "; ".join(err["msg"].removeprefix("Value error, ") for err in exc.errors())
        raise DefinitionInvalid(f"draft spec is invalid: {messages}") from None
    published_agents: list[dict[str, Any]] = []
    agent_drafts: list[dict[str, Any]] = []
    try:
        if publish_agent is not None:
            agent_drafts = unpublished_agent_drafts(conn, spec, tenant_id)
            published_agents = _publish_step_agents(
                conn, tenant_id, workflow_id, spec, publish_agent, created_via, expected_drafts)
    except OperationalError as exc:
        if getattr(exc.orig, "sqlstate", None) != _DEADLOCK:
            raise
        raise DefinitionConflict("concurrent publish, retry") from None
    spec, warnings = _workflow_problems_and_warnings(conn, tenant_id, workflow_id, spec, mcp_listings)
    _require_originals_allowed(spec, originals_allowed)

    spec_hash = canonical_workflow_hash(spec)
    latest = latest_workflow_version(conn, tenant_id, workflow_id)
    if latest is not None and latest.spec_hash == spec_hash and pins_of(latest.spec) == pins_of(spec.model_dump(mode="json")):
        raise DefinitionConflict(f"no changes since version {latest.version}")

    version = _insert_workflow_version(
        conn, tenant_id, workflow_id, (latest.version if latest else 0) + 1, spec.model_dump(mode="json"),
        spec_hash, created_by, created_via,
    )
    warnings += on_workflow_published(conn, tenant_id, workflow_id, spec)
    return Published(
        version, warnings, _bump(conn, WORKFLOWS, tenant_id, workflow_id),
        published_agents=tuple(published_agents), agent_drafts=tuple(agent_drafts),
    )


def _workflow_draft_hash(draft_spec: dict | None) -> str | None:
    if draft_spec is None:
        return None
    try:
        return canonical_workflow_hash(WorkflowSpec.model_validate(draft_spec))
    except ValidationError:
        return None


def restore_workflow_version(
    conn: Connection, tenant_id: str, workflow_id: str, version_num: int, *, created_by: str,
    created_via: str | None = None, discard_draft: bool = False, after_lock: Callable[[], None] | None = None,
    mcp_listings: McpListings | None = None, originals_allowed: Collection[str] = (),
) -> Published:
    """Roll back by publishing version `latest + 1` whose spec equals version `version_num`, like an
    agent restore: no version row is changed, the spec is re-validated under today's policy (what it
    points at, loop caps), the draft becomes the restored spec. 409 when the source is (or equals)
    the latest version or the draft has unpublished changes and `discard_draft` is not set. Workflow
    versions have no `restored_from` column, so the link is not stored. `mcp_tool` steps are checked and pinned
    again against `mcp_listings`, as at a publish."""
    workflow = lock_workflow(conn, tenant_id, workflow_id)
    if workflow.archived:
        raise DefinitionConflict(WORKFLOW_ARCHIVED)
    if after_lock is not None:
        after_lock()
    source = conn.execute(
        text(
            "SELECT version, spec, spec_hash FROM workflow_versions"
            " WHERE workflow_id = :id AND tenant_id = :t AND version = :v"
        ),
        {"id": str(workflow_id), "t": tenant_id, "v": version_num},
    ).first()
    if source is None:
        raise DefinitionNotFound("Version not found")
    latest = latest_workflow_version(conn, tenant_id, workflow_id)
    assert latest is not None  # the source exists
    if latest.version == source.version:
        raise DefinitionConflict(f"version {version_num} is already the latest version")
    same_spec = DefinitionConflict(f"version {version_num} has the same spec as the latest version {latest.version}")
    if latest.spec_hash == source.spec_hash and not pins_of(source.spec):
        raise same_spec
    if (
        not discard_draft
        and workflow.draft_spec is not None
        and _workflow_draft_hash(workflow.draft_spec) != latest.spec_hash
    ):
        raise DefinitionConflict(
            f"the draft has unpublished changes since version {latest.version}; publish them, "
            "or restore with discard_draft: true to replace the draft"
        )
    try:
        spec = WorkflowSpec.model_validate(source.spec)
    except ValidationError as exc:
        messages = "; ".join(err["msg"].removeprefix("Value error, ") for err in exc.errors())
        raise DefinitionInvalid(f"version {version_num} is no longer a valid workflow spec: {messages}") from None
    spec, warnings = _workflow_problems_and_warnings(conn, tenant_id, workflow_id, spec, mcp_listings)
    _require_originals_allowed(spec, originals_allowed)  # a restore is a publish
    # A spec without `mcp_tool` steps is restored byte for byte; one with them carries the pins of today.
    stored = spec.model_dump(mode="json") if pins_of(source.spec) else dict(source.spec)
    if latest.spec_hash == source.spec_hash and pins_of(latest.spec) == pins_of(stored):
        raise same_spec

    restored = _insert_workflow_version(
        conn, tenant_id, workflow_id, latest.version + 1, stored, source.spec_hash, created_by,
        created_via,
    )
    revision = conn.execute(
        text(
            "UPDATE workflows SET draft_spec = CAST(:spec AS jsonb), name = :name, updated_at = :now,"
            " revision = revision + 1 WHERE id = :id AND tenant_id = :t RETURNING revision"
        ),
        {"spec": _dump(stored), "name": spec.name, "now": _now(), "id": str(workflow_id), "t": tenant_id},
    ).scalar_one()
    warnings += on_workflow_published(conn, tenant_id, workflow_id, spec)
    return Published(restored, warnings, int(revision))


def pause_workflow_schedules(conn: Connection, tenant_id: str, workflow_id: str) -> list[str]:
    """Switch off the workflow's active schedules in the caller's transaction (a pause: `active`
    false, nothing deleted; resume with PATCH active=true). Returns the schedule ids paused."""
    table = WorkflowScheduleModel.__table__
    rows = conn.execute(
        update(table)
        .where(table.c.tenant_id == tenant_id, table.c.workflow_id == str(workflow_id), table.c.active.is_(True))
        .values(active=False, updated_at=_now(), revision=table.c.revision + 1)
        .returning(table.c.id)
    ).all()
    return sorted(str(r.id) for r in rows)


@dataclass(frozen=True)
class WorkflowArchiveFacts:
    """What archiving a workflow would touch, read together (no lock): its name, flag and revision, the active schedules
    it would pause (`(id, name)`, by id), the queued or running runs that would refuse it, and the names of the other
    non-archived workflows whose newest published version runs it as a `workflow` step."""

    name: str
    archived: bool
    revision: int
    schedules: tuple[tuple[str, str], ...]
    active_runs: int
    callers: tuple[str, ...]


MAX_CALLER_SCAN = 500


def workflow_archive_facts(conn: Connection, tenant_id: str, workflow_id: str) -> WorkflowArchiveFacts | None:
    """The facts an archive card needs; None when the tenant has no such workflow (another tenant's reads the same)."""
    row = conn.execute(
        text("SELECT name, archived, revision FROM workflows WHERE id = :id AND tenant_id = :t"),
        {"id": str(workflow_id), "t": tenant_id},
    ).first()
    if row is None:
        return None
    schedules = conn.execute(
        text("SELECT id, name FROM workflow_schedules WHERE tenant_id = :t AND workflow_id = :id AND active ORDER BY id"),
        {"id": str(workflow_id), "t": tenant_id},
    ).all()
    active = conn.execute(
        text(
            "SELECT count(*) FROM runs WHERE tenant_id = :t AND workflow_id = :id"
            " AND kind = 'workflow' AND status IN ('queued', 'running')"
        ),
        {"id": str(workflow_id), "t": tenant_id},
    ).scalar_one()
    others = conn.execute(
        text(
            "SELECT DISTINCT ON (w.id) w.name, v.spec FROM workflows w"
            " JOIN workflow_versions v ON v.workflow_id = w.id AND v.tenant_id = w.tenant_id"
            " WHERE w.tenant_id = :t AND w.archived IS NOT TRUE AND w.id <> :id"
            " ORDER BY w.id, v.version DESC LIMIT :n"
        ),
        {"id": str(workflow_id), "t": tenant_id, "n": MAX_CALLER_SCAN},
    ).all()
    callers = sorted({o.name for o in others if str(workflow_id) in referenced_workflow_ids(o.spec)})
    return WorkflowArchiveFacts(
        name=row.name, archived=bool(row.archived), revision=int(row.revision),
        schedules=tuple((str(r.id), r.name) for r in schedules), active_runs=int(active), callers=tuple(callers),
    )


def set_workflow_archived(
    conn: Connection, tenant_id: str, workflow_id: str, archived: bool, *, force: bool = False
) -> ArchiveResult:
    """Archive or unarchive the workflow (idempotent). An archive pauses the workflow's active
    schedules (listed in `paused_schedules`) and stamps `archived_at`; an unarchive clears the stamp
    and does not resume schedules. An archived workflow is hidden from the list, refuses new runs
    and schedules, and cannot be published or restored. 409 `runs_active` (with `active_runs`) when
    it has queued or running runs, unless `force`; a repeat archive of an archived workflow is never
    refused."""
    workflow = lock_workflow(conn, tenant_id, workflow_id)
    changed = bool(workflow.archived) != archived
    paused: list[str] = []
    if changed and archived and not force:
        active = conn.execute(
            text(
                "SELECT count(*) FROM runs WHERE tenant_id = :t AND workflow_id = :id"
                " AND kind = 'workflow' AND status IN ('queued', 'running')"
            ),
            {"id": str(workflow_id), "t": tenant_id},
        ).scalar_one()
        if active:
            raise DefinitionConflict(
                f"workflow has {active} queued or running run(s); wait for them, cancel them, or archive with force=true",
                code=RUNS_ACTIVE,
                active_runs=int(active),
            )
    revision = workflow.revision
    if changed:
        revision = conn.execute(
            text(
                "UPDATE workflows SET archived = :a, archived_at = :at, updated_at = :now, revision = revision + 1"
                " WHERE id = :id AND tenant_id = :t RETURNING revision"
            ),
            {"a": archived, "at": _now() if archived else None, "now": _now(), "id": str(workflow_id), "t": tenant_id},
        ).scalar_one()
    if archived:
        paused = pause_workflow_schedules(conn, tenant_id, workflow_id)
    return ArchiveResult(str(workflow.id), workflow.name, archived, False, changed, tuple(paused), int(revision))


__all__ = [
    "AgentPublisher",
    "ArchiveResult",
    "CHANGED_SINCE_APPROVAL",
    "Published",
    "WORKFLOW_ARCHIVED",
    "WorkflowArchiveFacts",
    "binding_hash",
    "draft_binding",
    "latest_agent_version",
    "latest_workflow_version",
    "lock_agent",
    "lock_workflow",
    "pause_workflow_schedules",
    "publish_agent",
    "publish_workflow",
    "referencing_workflows",
    "restore_agent_version",
    "restore_workflow_version",
    "workflow_archive_facts",
    "set_agent_archived",
    "set_workflow_archived",
    "with_workflow_marker",
]
