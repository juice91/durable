"""Importing a workflow file (n8n JSON or Dify DSL) as drafts (docs/workflows/import.md).

The converter (`eap_workflow_import`, pure) turns the file into Architect-format drafts and a report. A preview
answers them and creates nothing. An import creates the agent and workflow drafts, one `workflow_imports` row and one
audit row in a single transaction, for a person who may create both and attests the right to use the file. Nothing is
published, scheduled or triggered, no connection is made, and the file is not stored.

Two things a person confirms. The literal secrets of the file: a preview keeps their values in a sealed, short-lived
session (never answered), and an import stores the ones the person ticked, as their own action in the same transaction;
the others stay `secret:import-...` placeholders. Only a person does this, never a key or a run. The e-mail addresses:
each is a workflow input, and the address is kept only as that input's default where the person ticks it.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Any

from eap_iam import acting_key, key_owner
from sqlalchemy.engine import Connection

from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.architect import ArchitectService, DraftSet
from eap_api.services.errors import Forbidden, InvalidInput, NotFound, TooManyRequests
from eap_api.services.secrets import SECRET_NAME_INVALID, SecretService
from eap_api.services.workflow_import_sessions import ImportSessions, session_expired
from eap_api.workflows.import_schemas import SecretChoice
from eap_run_store import (
    AuditEntry,
    NewWorkflowImport,
    WorkflowImportStore,
    add_audit,
    add_import,
    add_import_draft,
)
from eap_schemas.import_resolution import walk_steps, without_input_defaults
from eap_schemas.secrets import is_secret_name
from eap_workflow_import import Findings, ImportBundle, ImportRejected, convert_with_findings
from eap_workflow_import.clean import Cleaner

# Conversions at once in this process: each is bounded in size and time, and runs in a worker thread.
MAX_CONVERSIONS = 2
CONVERSIONS = threading.BoundedSemaphore(MAX_CONVERSIONS)
MAX_SOURCE_URL = 2000
AUDIT_ACTION = "workflow.import"

# One sentence per refusal; never text of the file.
REFUSALS = {
    "too_large": "The file is larger than 2 MiB.",
    "not_utf8": "The file is not UTF-8 text.",
    "parse_failed": "The file is not valid JSON or YAML.",
    "too_deep": "The file is nested too deeply.",
    "too_many_nodes": "The workflow has too many nodes or connections.",
    "aliases_refused": "YAML aliases are not accepted.",
    "unknown_format": "The file is neither an n8n workflow nor a Dify app.",
    "not_a_workflow": "The file holds no workflow of that format.",
    "empty_workflow": "The workflow has no nodes to convert.",
    "conversion_failed": "The file could not be converted.",
}


def _import_tags(format: str, import_id: str) -> list[str]:
    """The tags of a secret an import stored (docs/secrets.md): that it was imported, from which tool, by which import."""
    return [f"import:{import_id}", "source:import", f"source:{format}"]


def _check_source(source: str | None) -> None:
    """The address a person gives is recorded as it is, so it must be a plain web address without credentials."""
    if source is None:
        return
    removed: list[str] = []
    cleaner = Cleaner(removed.append)
    cleaner.text(source, MAX_SOURCE_URL)
    cleaner.url(source)
    if removed or not source.startswith(("https://", "http://")) or any(c.isspace() for c in source):
        raise InvalidInput(
            "The source must be a web address (http or https) without a password, key or e-mail address.",
            code="source_not_allowed",
        )


class WorkflowImportService(AccessBound):
    def __init__(
        self, architect: ArchitectService, store: WorkflowImportStore, access: Access | None = None,
        secrets: SecretService | None = None, sessions: ImportSessions | None = None,
    ) -> None:
        self._architect, self._store, self._access = architect, store, access
        self._secrets, self._sessions = secrets, sessions

    def bind_access(self, access: Access | None) -> "WorkflowImportService":
        self._access = access
        self._architect.bind_access(access)
        if self._secrets is not None:
            self._secrets.bind_access(access)
        return self

    def _person(self) -> bool:
        """Whether the caller is a person (not a key or a run): only a person sees addresses and stores secrets."""
        return self._access is None or self._access.principal.kind == "user"

    def _subject(self) -> str:
        return "" if self._access is None else self._access.principal.subject

    def _convert(
        self, tenant_id: str, content: str, format: str | None, file_name: str | None,
        secret_names: dict[str, str] | None = None, email_defaults: Sequence[str] = (),
    ) -> tuple[ImportBundle, Findings]:
        allowlist = self._architect.build_allowlist(tenant_id, mcp_servers=set())
        if not CONVERSIONS.acquire(blocking=False):
            raise TooManyRequests(
                "Other files are being converted; try again in a moment.", retry_after=5, code="import_busy")
        try:
            return convert_with_findings(
                content.encode("utf-8"), format=format, file_name=file_name, allowlist=allowlist,
                secret_names=secret_names, email_defaults=email_defaults)
        except ImportRejected as exc:
            raise InvalidInput(REFUSALS[exc.code], code=exc.code) from None
        finally:
            CONVERSIONS.release()

    def preview(self, tenant_id: str, content: str, format: str | None, file_name: str | None) -> dict[str, Any]:
        """The drafts and the report an import would make, and what a person confirms. Creates nothing: the only write
        is the sealed session of a person who may store the secrets found."""
        bundle, found = self._convert(tenant_id, content, format, file_name)
        person = self._person()
        may_store = bool(
            person and self._secrets is not None and self._sessions is not None and self._secrets.may_create())
        session = None
        if may_store and found.secrets:
            session = self._sessions.open(
                tenant_id, self._subject(), bundle.source.sha256, {s.key: s.value for s in found.secrets})
        return {
            **bundle.model_dump(mode="json"),
            "secrets": [
                {"key": s.key, "name": s.suggested_name, "node": s.node, "field": s.field, "hint": s.hint,
                 "used_by": list(s.used_by)}
                for s in found.secrets
            ] if person else [],
            # A key or a run gets no address back: what they are answered is kept in their run records.
            "emails": [
                {"key": e.key, "input": e.input, "workflow": e.workflow, "node": e.node, "field": e.field,
                 **({"address": e.address} if person else {})}
                for e in found.emails
            ],
            "can_store_secrets": may_store,
            "session_id": None if session is None else session[0],
            "session_expires_at": None if session is None else session[1].isoformat(),
        }

    def create(
        self, tenant_id: str, user_id: str, content: str, format: str | None, file_name: str | None,
        source: str | None, *, session_id: str | None = None, secrets: Sequence[SecretChoice] = (),
        email_defaults: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Create the drafts, the chosen secrets and the record of one import, all or none. The caller has attested the
        right to use the file."""
        principal = None if self._access is None else self._access.principal
        if principal is not None and (principal.agent_ids is not None or principal.workflow_ids is not None):
            raise Forbidden(
                "This key is restricted to specific agents and workflows and cannot import.", code="forbidden")
        acl.require(self._access, "create", "workflow", None)
        acl.require(self._access, "create", "agent", None)
        _check_source(source)
        names = self._check_choices(secrets)
        bundle, found = self._convert(tenant_id, content, format, file_name, names, email_defaults)
        if unknown := set(names) - {s.key for s in found.secrets}:
            raise InvalidInput(
                f"The file has no secret at {len(unknown)} of the chosen places.", code="unknown_secret_item")
        if set(email_defaults) - {e.key for e in found.emails}:
            raise InvalidInput("The file has no address for a chosen default.", code="unknown_email_item")
        stored, reused = self._resolve_secrets(tenant_id, bundle.source.sha256, session_id, secrets, found)
        actor_kind, subject, on_behalf_of, attested_by = "user", user_id, None, user_id
        if principal is not None:
            actor_kind, subject, on_behalf_of = principal.kind, principal.subject, principal.on_behalf_of
            attested_by = (key_owner(principal) if acting_key(principal) else None) or on_behalf_of or subject
        recorded: dict[str, str] = {}
        tags: list[str] = []

        def record(conn: Connection, made: DraftSet) -> None:
            if session_id is not None and self._sessions is not None:
                ended = self._sessions.end_in(conn, tenant_id, session_id, self._subject())
                if not ended and any(c.value is None and not c.reuse for c in secrets):
                    raise session_expired()  # used or expired since it was read
            for name, value in stored.items():
                self._secrets.add_in(conn, tenant_id, attested_by, name, value)
            for name in reused:
                self._secrets.keep_in(conn, tenant_id, name)
            report = bundle.report.model_dump(mode="json")
            recorded["id"] = import_id = add_import(conn, NewWorkflowImport(
                tenant_id=tenant_id, format=bundle.source.format, sha256=bundle.source.sha256,
                file_name=bundle.source.file_name, source_url=source, attested_by=attested_by,
                workflow_ids=[w.row_id for w in made.workflows], agent_ids=[a.row_id for a in made.agents],
                report=report,
            ))
            for source_spec, draft in zip(bundle.workflows, made.workflows, strict=True):
                steps = {s["id"] for s in walk_steps(draft.spec.get("steps"))}
                add_import_draft(
                    conn, tenant_id, import_id, draft.row_id, without_input_defaults(draft.spec),
                    {k: v for k, v in found.open_parameters.items() if k in steps})
            if stored:
                tags.extend(_import_tags(bundle.source.format, import_id))
                self._secrets.tag_in(conn, tenant_id, list(stored), tags)
            add_audit(conn, AuditEntry(
                tenant_id=tenant_id, actor_kind=actor_kind, actor_subject=subject, on_behalf_of=on_behalf_of,
                action=AUDIT_ACTION, outcome="success", resource_kind="workflow_import", resource_id=import_id,
                detail={"format": bundle.source.format, "sha256": bundle.source.sha256,
                        "workflows": len(made.workflows), "agents": len(made.agents),
                        "secrets_stored": len(stored), "secrets_reused": len(reused)},
            ))

        made = self._architect.create_drafts(
            tenant_id, bundle.agents, bundle.workflows, number_taken_names=True, also=record)
        if stored:
            self._secrets.added(tenant_id, list(stored), tags)
        return {
            "secrets": {"stored": list(stored), "reused": reused},
            "id": recorded["id"], "source": bundle.source.model_dump(mode="json"),
            "workflows": [{"workflow_id": w.row_id, "slug": w.slug, "name": w.name} for w in made.workflows],
            "agents": [
                {"agent_id": a.row_id, "slug": a.slug, "name": a.name, "source_id": a.source_id} for a in made.agents
            ],
            "suggested": list(bundle.suggested), "report": bundle.report.model_dump(mode="json"),
        }

    def _check_choices(self, secrets: Sequence[SecretChoice]) -> dict[str, str]:
        """The choices are a person's, well formed and consistent: `{item key: secret name}`."""
        if not secrets:
            return {}
        if not self._person() or self._secrets is None:
            raise Forbidden(
                "Only a person can store the secrets of a file, in Studio. Import without them, then store them there.",
                code="not_a_person")
        if not all(is_secret_name(c.name) for c in secrets):
            raise InvalidInput("secret name must match ^[a-z][a-z0-9_.-]{0,63}$", code=SECRET_NAME_INVALID)
        names = {c.key: c.name for c in secrets}
        if len(names) != len(secrets):
            raise InvalidInput("A detected secret is chosen twice.", code="duplicate_secret_item")
        if any(c.reuse and c.value is not None for c in secrets):
            raise InvalidInput("A reused secret takes no value: it is not changed.", code="reuse_takes_no_value")
        return names

    def _resolve_secrets(
        self, tenant_id: str, sha256: str, session_id: str | None, secrets: Sequence[SecretChoice], found: Findings
    ) -> tuple[dict[str, str], list[str]]:
        """What to write: `({new name: value}, reused names)`, each checked before anything is written."""
        if not secrets:
            return {}, []
        held = None
        if session_id is not None and self._sessions is not None:
            held = self._sessions.values(tenant_id, session_id, self._subject(), sha256)
        stored: dict[str, str] = {}
        reused: dict[str, None] = {}
        for choice in secrets:
            if choice.reuse:
                reused[choice.name] = None
                continue
            value = choice.value.get_secret_value() if choice.value is not None else (held or {}).get(choice.key)
            if value is None:
                raise session_expired()
            if stored.setdefault(choice.name, value) != value:
                raise InvalidInput(
                    "One name was chosen for two different values.", code="duplicate_secret_name")
        if set(stored) & set(reused):
            raise InvalidInput("One name is both stored and reused.", code="duplicate_secret_name")
        # A name is shown and recorded: it must not carry a value.
        values = [s.value.lower() for s in found.secrets] + [v.lower() for v in stored.values()]
        if any(len(v) >= 8 and v in name for v in values for name in (*stored, *reused)):
            raise InvalidInput("A secret's name must not hold a secret value.", code="secret_name_holds_value")
        for name in stored:
            self._secrets.check_new(tenant_id, name)
        for name in reused:
            self._secrets.check_reuse(tenant_id, name)
        return stored, list(reused)

    def list(self, tenant_id: str, limit: int = 20) -> dict[str, Any]:
        """Past imports, newest first, without their reports."""
        acl.require(self._access, "read", "tenant", None)
        found = self._store.list(tenant_id, limit=limit)
        return {"items": [{k: v for k, v in _wire(row).items() if k != "report"} for row in found]}

    def get(self, tenant_id: str, import_id: str) -> dict[str, Any]:
        acl.require(self._access, "read", "tenant", None)
        row = self._store.get(tenant_id, import_id)
        if row is None:
            raise NotFound("No import has that id.", code="import_not_found")
        return _wire(row)


def _wire(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "created_at": row["created_at"].isoformat()}
