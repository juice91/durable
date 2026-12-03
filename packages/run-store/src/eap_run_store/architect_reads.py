"""Reads of the definitions the Architect has an id (slug) for: what the Architect page's workflow form opens.

Every query is filtered by tenant. Functions take a SQLAlchemy `Connection`."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from eap_schemas.architect import as_uuid

_WORKFLOW = (
    "SELECT w.id, w.slug, w.draft_spec, w.archived, w.revision,"
    " (SELECT max(v.version) FROM workflow_versions v WHERE v.workflow_id = w.id AND v.tenant_id = w.tenant_id)"
    " AS version FROM workflows w WHERE w.tenant_id = :t AND w.slug IS NOT NULL AND "
)
_AGENT_IDS = "SELECT id, slug FROM agents WHERE tenant_id = :t AND slug IS NOT NULL AND NOT builtin"
_WORKFLOW_IDS = "SELECT id, slug FROM workflows WHERE tenant_id = :t"


def architect_workflow(conn: Connection, tenant_id: str, ref: str) -> Any:
    """(id, slug, draft_spec, archived, revision, version) of the tenant's workflow with this slug or row id that has
    an Architect id, else None."""
    row_id = as_uuid(ref)
    sql = _WORKFLOW + ("w.id = :r" if row_id else "w.slug = :r")
    return conn.execute(text(sql), {"t": tenant_id, "r": row_id or ref}).first()


def architect_agent_ids(conn: Connection, tenant_id: str) -> dict[str, str]:
    """Row id -> slug of the tenant's Architect-made agents, archived ones included."""
    return {str(r.id): r.slug for r in conn.execute(text(_AGENT_IDS), {"t": tenant_id})}


def architect_workflow_ids(conn: Connection, tenant_id: str) -> dict[str, str]:
    """Row id -> the id a workflow step names a workflow by (its slug, else the row id)."""
    return {str(r.id): r.slug or str(r.id) for r in conn.execute(text(_WORKFLOW_IDS), {"t": tenant_id})}
