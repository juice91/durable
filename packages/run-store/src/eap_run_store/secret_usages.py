"""The stored definitions that may name a tenant secret (docs/secrets.md, "Where a secret is used"). Reads only,
every query filtered by tenant; what counts as a reference is decided by the caller."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Text, cast, func, or_, select, tuple_
from sqlalchemy.engine import Engine

from eap_run_store.definition_tables import BY_KIND
from eap_run_store.sub_workflows import workflow_row, workflow_version
from eap_schemas.secrets import SECRET_REF_PREFIX


@dataclass(frozen=True)
class StoredDefinition:
    """An agent or workflow: its draft, its newest published version number, and the specs of the versions loaded."""

    kind: str
    id: str
    name: str
    archived: bool
    draft: Any
    latest_version: int | None
    versions: Mapping[int, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PublishedWorkflow:
    id: str
    name: str
    version: int
    spec: Any


class SecretUsageStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def definitions(self, tenant_id: str, kind: str, definition_id: str | None = None) -> list[StoredDefinition]:
        """The tenant's definitions of `kind` ("agent" or "workflow"), or the one `definition_id` names: each with
        its newest version and every older version whose spec mentions a secret reference or declares secrets."""
        tables = BY_KIND[kind]
        d, v = tables.definitions, tables.versions
        owner = v.c[tables.owner]
        heads = select(d.c.id, d.c.name, d.c.archived, d.c.draft_spec).where(d.c.tenant_id == tenant_id)
        newest = select(owner, func.max(v.c.version)).where(v.c.tenant_id == tenant_id).group_by(owner)
        if definition_id is not None:
            heads = heads.where(d.c.id == definition_id)
            newest = newest.where(owner == definition_id)
        versions = select(owner, v.c.version, v.c.spec).where(v.c.tenant_id == tenant_id)
        if definition_id is None:
            mentions = cast(v.c.spec, Text).contains(SECRET_REF_PREFIX, autoescape=True)
            if kind == "agent":  # `AgentSpec.secrets` holds bare names
                mentions = or_(mentions, cast(v.c.spec, Text).contains('"secrets"', autoescape=True))
            versions = versions.where(or_(mentions, tuple_(owner, v.c.version).in_(newest)))
        else:
            versions = versions.where(tuple_(owner, v.c.version).in_(newest))
        with self._engine.connect() as conn:
            latest = {str(row[0]): row[1] for row in conn.execute(newest)}
            specs: dict[str, dict[int, Any]] = {}
            for row in conn.execute(versions):
                specs.setdefault(str(row[0]), {})[row[1]] = row[2]
            return [
                StoredDefinition(
                    kind, str(row.id), row.name, bool(row.archived), row.draft_spec, latest.get(str(row.id)),
                    specs.get(str(row.id), {}),
                )
                for row in conn.execute(heads.order_by(d.c.name, d.c.id))
            ]

    def version_spec(self, tenant_id: str, kind: str, definition_id: str, version: int) -> Any:
        """The stored spec of one published version of a definition, None when there is none."""
        tables = BY_KIND[kind]
        v = tables.versions
        query = select(v.c.spec).where(
            v.c.tenant_id == tenant_id, v.c[tables.owner] == definition_id, v.c.version == version
        )
        with self._engine.connect() as conn:
            return conn.execute(query).scalar_one_or_none()

    def published_workflow(self, tenant_id: str, workflow_id: str, version: int | None) -> PublishedWorkflow | None:
        """The tenant's published `version` (None: the latest) of a workflow, None when there is none."""
        with self._engine.connect() as conn:
            found = workflow_version(conn, tenant_id, workflow_id, version)
            if found is None:
                return None
            head = workflow_row(conn, tenant_id, workflow_id)
        return PublishedWorkflow(str(workflow_id), head.name, found.version, found.spec)


__all__ = ["PublishedWorkflow", "SecretUsageStore", "StoredDefinition"]
