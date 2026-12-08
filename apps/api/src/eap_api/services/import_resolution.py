"""The Architect resolves an import's open items (docs/workflows/import.md, "Ask the Architect").

A person, or an API key with `manage`, asks about one imported workflow. The platform reads what is open, writes the
Architect's task (the imported text in a delimited data block), and starts the tenant's Architect on its published
version narrowed to this task (`eap_schemas.import_resolution.resolve_spec`): read tools, one draft save of that one
workflow, and with `complete` the catalog install behind a person's approval. Only a model of the platform's own gateway
reads the file's text. The worker limits what the save may write. When the run ends, its answer is judged against the
saved draft and stored; nothing here publishes, schedules, stores a secret or changes an allowlist, and no code acts on
a tool proposal.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from eap_api.models import AgentModel
from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.architect import ArchitectService, require_architect
from eap_api.services.errors import Conflict, Forbidden, NotFound
from eap_api.services.masking import mask_value
from eap_api.services.run_options import version_row
from eap_api.services.runs import RunService
from eap_api.services.workflows import WorkflowService
from eap_connected_accounts import DIRECTORY
from eap_observability.redaction import redact
from eap_run_store import (
    TERMINAL_RUN_STATUSES,
    AuditEntry,
    AuditStore,
    ImportResolutionStore,
    NewImportResolution,
    ResolutionRunning,
    RunStore,
    WorkflowImportStore,
)
from eap_run_store.mcp_catalog import CatalogStore
from eap_run_store.secrets import SecretStore
from eap_schemas.capability_gaps import known_gaps
from eap_schemas.import_resolution import (
    GATEWAY_PROVIDERS,
    MAX_DATA_BYTES,
    OpenImportItem,
    brief,
    judge,
    open_items,
    resolve_spec,
    serves,
    service_of,
    step_kind_lines,
    walk_steps,
    without_input_defaults,
)
from eap_schemas.supervision import widening_reasons

AUDIT_ACTION = "workflow.import.resolve"
# A row whose run never appeared (the request died between the two writes) is given up after this long.
START_GRACE = timedelta(minutes=2)
_MAX_INSTRUCTIONS = 1500
_MAX_AGENTS = 8
_ASKERS = ("user", "api_key")


class ImportResolutionService(AccessBound):
    def __init__(
        self, session: Session, imports: WorkflowImportStore, resolutions: ImportResolutionStore,
        architect: ArchitectService, runs: RunService, run_store: RunStore, catalog: CatalogStore,
        secrets: SecretStore, audit: AuditStore, access: Access | None = None,
    ) -> None:
        self._db = session
        self._imports, self._resolutions = imports, resolutions
        self._architect, self._runs, self._run_store = architect, runs, run_store
        self._catalog, self._secrets, self._audit = catalog, secrets, audit
        self._access = access

    def bind_access(self, access: Access | None) -> "ImportResolutionService":
        self._access = access
        self._architect.bind_access(access)
        self._runs.bind_access(access)
        return self

    # ------------------------------------------------------------------------------------------- reading

    def get(self, tenant_id: str, workflow_id: str, *, masked: bool = False) -> dict[str, Any]:
        """What is open in an imported workflow and the latest answer of the Architect. An ended run's answer is judged
        and stored the first time it is read. `masked`: the run's error as an MCP caller gets it (`services.masking`);
        the answer's items were scrubbed before they were stored, and the drafts are definitions."""
        workflow, _ = WorkflowService(self._db, self._access).get(tenant_id, workflow_id)
        record = self._import(tenant_id, workflow["id"])
        row = self._resolutions.latest(tenant_id, workflow["id"])
        run = None
        if row is not None:
            row, run = self._settle(tenant_id, row, workflow, record)
        draft = workflow["draft_spec"] or {}
        items = self._open(tenant_id, record, draft)
        kept = self._imports.draft_of(tenant_id, workflow["id"])
        original = None if kept is None else kept["original_spec"]
        if original is None and row is not None:
            original = row["baseline_spec"]  # an import from before the originals were kept
        return {
            "workflow_id": workflow["id"], "import_id": record["id"],
            "open_items": [i.model_dump(mode="json") for i in items],
            "original": original, "draft": without_input_defaults(draft),
            "resolution": None if row is None else _masked_wire(row, run) if masked else _wire(row, run),
        }

    def _import(self, tenant_id: str, workflow_id: str) -> dict[str, Any]:
        record = self._imports.for_workflow(tenant_id, workflow_id)
        if record is None:
            raise NotFound("This workflow was not created by an import.", code="not_imported")
        return record

    def _open(self, tenant_id: str, record: Mapping[str, Any], draft: Mapping[str, Any]) -> list[OpenImportItem]:
        stored = {s["name"] for s in self._secrets.names(tenant_id)}
        agent_ids = [str(s.get("agent_id")) for s in walk_steps(draft.get("steps")) if s.get("type") == "agent"]
        knowing = {
            str(row.id) for row in self._db.query(AgentModel.id, AgentModel.draft_spec).filter(
                AgentModel.tenant_id == tenant_id, AgentModel.id.in_(agent_ids))
            if (row.draft_spec or {}).get("knowledge_bases")
        } if agent_ids else set()
        return open_items(record["report"], draft, stored_secrets=stored, agents_with_knowledge=knowing)

    # ------------------------------------------------------------------------------------------- asking

    def start(self, tenant_id: str, workflow_id: str, *, complete: bool = False) -> dict[str, Any]:
        """Ask the Architect about the open items of one imported workflow; answers as `get`."""
        who = self._asker()
        workflows = WorkflowService(self._db, self._access)
        workflow, revision = workflows.get(tenant_id, workflow_id)
        wid = workflow["id"]
        acl.require(self._access, "edit", "workflow", wid)
        record = self._import(tenant_id, wid)
        if workflow["archived"]:
            raise Conflict("The workflow is archived; unarchive it first.", code="archived")
        draft = workflow["draft_spec"]
        if not isinstance(draft, dict):
            raise Conflict("The workflow has no draft.", code="no_draft")
        latest = self._resolutions.latest(tenant_id, wid)
        if latest is not None and latest["status"] == "running":
            latest, _ = self._settle(tenant_id, latest, workflow, record)
            if latest["status"] == "running":
                raise _running()
        items = self._open(tenant_id, record, draft)
        if not items:
            raise Conflict("Nothing is open in this workflow.", code="nothing_open")
        architect_id, version = require_architect(self._db, tenant_id)
        spec = version_row(self._db, architect_id, version).spec
        _require_gateway(spec)
        acl.require(self._access, "run", "agent", architect_id)
        slug = workflows.ensure_slug(tenant_id, wid)
        task = self._brief(tenant_id, slug, record, workflow, items, complete)
        run_id = uuid.uuid4()
        try:
            row = self._resolutions.create(NewImportResolution(
                tenant_id=tenant_id, import_id=record["id"], workflow_id=wid, workflow_slug=slug,
                run_id=str(run_id), requested_by=who, complete=complete,
                items=[i.model_dump(mode="json") for i in items], baseline_spec=without_input_defaults(draft),
                baseline_revision=revision,
            ))
        except ResolutionRunning:
            raise _running() from None
        try:
            self._runs.start_snapshot_run(
                tenant_id, uuid.UUID(architect_id), run_id=run_id, spec=resolve_spec(spec, complete=complete),
                input_text=task)
        except Exception:
            self._resolutions.finish(tenant_id, row["id"], "failed", {
                "items": [], "widens": [], "changed": False, "error": "run_not_started"})
            raise
        self._record(tenant_id, wid, row["id"], str(run_id), complete, len(items))
        return self.get(tenant_id, wid)

    def _asker(self) -> str:
        """Who asks: a person, or a key with `manage` that is not limited to listed agents or workflows. Never a run."""
        principal = None if self._access is None else self._access.principal
        if principal is None:
            return ""
        if principal.kind not in _ASKERS or (principal.kind == "api_key" and "manage" not in principal.scopes):
            raise Forbidden(
                "Only a person, or an API key with the manage scope, can ask the Architect about an import.",
                code="not_a_person_or_manage_key")
        if principal.agent_ids is not None or principal.workflow_ids is not None:
            raise Forbidden(
                "This key is restricted to specific agents and workflows and cannot ask the Architect.",
                code="forbidden")
        return principal.subject

    def _record(self, tenant_id: str, workflow_id: str, resolution_id: str, run_id: str, complete: bool,
                count: int) -> None:
        principal = None if self._access is None else self._access.principal
        self._audit.record(AuditEntry(
            tenant_id=tenant_id, actor_kind="user" if principal is None else principal.kind,
            actor_subject="" if principal is None else principal.subject,
            on_behalf_of=None if principal is None else principal.on_behalf_of,
            action=AUDIT_ACTION, outcome="success", resource_kind="workflow", resource_id=workflow_id,
            detail={"resolution_id": resolution_id, "run_id": run_id, "complete": complete, "items": count},
        ))

    # ------------------------------------------------------------------------------------------- the task

    def _routes(self, tenant_id: str, items: list[OpenImportItem], servers: list[str]) -> dict[str, str]:
        """Item id -> how the tenant can reach the item's service today: an enabled MCP server, else a catalog entry,
        else a provider a person can connect an account at."""
        found: dict[str, str] = {}
        for item in items:
            service = service_of(item)
            if service is None:
                continue
            server = next((s for s in servers if serves(service, s)), None)
            entry = None if server else next(
                (e for e in self._catalog.search(service, 20, None) if serves(service, e.name)), None)
            app = next((a for a in DIRECTORY.values() if service == a.id.replace("-", "")), None)
            if server is not None:
                found[item.id] = (
                    f"The enabled MCP server {server!r} serves {service}: give an agent its tool (a person approves "
                    "each call) and use that agent in this step.")
            elif item.reason == "connected_account" and app is not None:
                found[item.id] = f"Connect your {app.title} account in Settings, then use an agent that may use it."
            elif entry is not None:
                found[item.id] = (
                    f"The MCP catalog entry {entry.name!r} (version {entry.version}) serves {service}: install it "
                    "(each install asks a person), then give an agent its tool.")
        return found

    def _brief(
        self, tenant_id: str, slug: str, record: Mapping[str, Any], workflow: Mapping[str, Any],
        items: list[OpenImportItem], complete: bool,
    ) -> str:
        allowlist = self._architect.build_allowlist(tenant_id, mcp_servers=set())
        servers = [s.name for s in allowlist.mcp_servers]
        draft, report = without_input_defaults(workflow["draft_spec"]), record["report"]
        kept = self._imports.draft_of(tenant_id, workflow["id"]) or {}
        agents = self._db.query(AgentModel.slug, AgentModel.name, AgentModel.draft_spec).filter(
            AgentModel.tenant_id == tenant_id, AgentModel.id.in_(record["agent_ids"])
        ).order_by(AgentModel.slug).limit(_MAX_AGENTS).all()
        platform = {
            "workflow_id": slug,
            "open_items": [
                {"id": i.id, "kind": i.kind, "step_ids": list(i.step_ids), "reason": i.reason} for i in items],
            "catalog_routes": self._routes(tenant_id, items, servers),
            "allowlist": {
                "tools": [{"id": t.id, "title": t.title} for t in allowlist.tools],
                "mcp_servers": servers,
                "models": [m.id for m in allowlist.models][:40],
                "agents": [a.id for a in allowlist.agents][:100],
                "workflows": [w.id for w in allowlist.workflows][:100],
            },
            "step_kinds": step_kind_lines(),
            "known_gaps": [{"id": g.id, "title": g.title} for g in known_gaps()],
        }
        shown = draft if len(json.dumps(draft, ensure_ascii=False).encode()) <= MAX_DATA_BYTES else None
        step_ids = {s for i in items for s in i.step_ids}
        imported = {
            "workflow_name": workflow["name"],
            "draft": shown,
            **({} if shown else {"draft_omitted": "too large to include: read it with platform__get_workflow"}),
            "open_item_sources": [
                {"id": i.id, "source_node_type": i.source_node_type, "service": i.service, "hint": i.hint}
                for i in items],
            "node_parameters": {
                k: v for k, v in (kept.get("open_parameters") or {}).items() if k in step_ids},
            "agents": [
                {"id": a.slug, "name": a.name,
                 "instructions": str((a.draft_spec or {}).get("instructions") or "")[:_MAX_INSTRUCTIONS]}
                for a in agents],
            "report": {
                "required_secrets": report.get("required_secrets") or [],
                "required_connections": report.get("required_connections") or [],
                "warnings": (report.get("warnings") or [])[:40],
            },
        }
        return brief(slug, platform, imported, complete=complete)

    # ------------------------------------------------------------------------------------------- the answer

    def _settle(
        self, tenant_id: str, row: dict[str, Any], workflow: Mapping[str, Any], record: Mapping[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """`(the row, its run)`: a running row whose run has ended is judged and stored (the first caller's result
        stays)."""
        run = self._run_store.get_run(tenant_id, uuid.UUID(row["run_id"]))
        if row["status"] != "running":
            return row, run
        if run is None and datetime.now(UTC) - row["created_at"] < START_GRACE:
            return row, None
        if run is not None and run["status"] not in TERMINAL_RUN_STATUSES:
            return row, run
        completed = run is not None and run["status"] == "completed"
        draft = workflow["draft_spec"] or {}
        asked = [OpenImportItem.model_validate(i) for i in row["items"]]
        servers = [s.name for s in self._architect.build_allowlist(tenant_id, mcp_servers=set()).mcp_servers]
        results = judge(
            asked, _answer(run) if completed else None,
            still_open={i.id for i in self._open(tenant_id, record, draft)},
            steps={str(s.get("id")) for s in walk_steps(draft.get("steps"))},
            reach=self._routes(tenant_id, asked, servers), gap_ids={g.id for g in known_gaps()}, failed=not completed,
        )
        draft = without_input_defaults(draft)
        changed = draft != row["baseline_spec"]
        result = {
            "items": [r.model_dump(mode="json") for r in results],
            "widens": widening_reasons([row["baseline_spec"]], [draft]) if changed else [],
            "changed": changed,
            "error": None if completed else (
                "run_not_started" if run is None else str(run.get("error") or run["status"])[:300]),
        }
        self._resolutions.finish(tenant_id, row["id"], "completed" if completed else "failed", result)
        return self._resolutions.get(tenant_id, row["id"]) or row, run


def _require_gateway(spec: Mapping[str, Any]) -> None:
    model = spec.get("model") or {}
    if model.get("provider") not in GATEWAY_PROVIDERS:
        raise Conflict(
            f"The Architect's model is {model.get('provider')}:{model.get('name')}, which the platform's own gateway "
            "does not serve. Text of an imported file is only sent to a gateway model: choose a litellm model for the "
            "Architect on its page, then ask again.", code="architect_model_not_gateway")


def _running() -> Conflict:
    return Conflict("The Architect is already working on this workflow.", code="resolution_running")


def _scrub(value: Any, depth: int = 0) -> Any:
    """The model's answer with anything credential-shaped removed."""
    if depth > 12:
        return None
    if isinstance(value, str):
        return redact(value, max_length=2000)
    if isinstance(value, dict):
        return {redact(str(k), max_length=200): _scrub(v, depth + 1) for k, v in list(value.items())[:100]}
    if isinstance(value, list):
        return [_scrub(v, depth + 1) for v in value[:100]]
    return value


def _answer(run: Mapping[str, Any] | None) -> Any:
    try:
        return _scrub(json.loads((run or {}).get("output") or ""))
    except ValueError:
        return None


def _wire(row: Mapping[str, Any], run: Mapping[str, Any] | None) -> dict[str, Any]:
    result = row.get("result") or {}
    return {
        "id": row["id"], "run_id": row["run_id"], "run_status": None if run is None else run["status"],
        "status": row["status"], "complete": row["complete"], "requested_by": row["requested_by"],
        "created_at": row["created_at"].isoformat(),
        "finished_at": None if row["finished_at"] is None else row["finished_at"].isoformat(),
        "baseline_revision": row["baseline_revision"],
        "items": result.get("items") or [], "widens": result.get("widens") or [],
        "changed": bool(result.get("changed")), "error": result.get("error"),
    }


def _masked_wire(row: Mapping[str, Any], run: Mapping[str, Any] | None) -> dict[str, Any]:
    wire = _wire(row, run)
    error = wire["error"]
    if error is not None:
        # From the run's whole error: the stored one is already cut.
        error = mask_value(run["error"])[:300] if run is not None and run.get("error") else mask_value(error)
    return {**wire, "error": error}
