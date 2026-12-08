"""Every platform resource with its tenant and creator, for a policy plug-in's reconcile and backfill (IAM design 5.6).

Read only: one SELECT per resource kind, no write. It implements `eap_iam.ResourceCatalog` structurally (this package does
not import the IAM interfaces). The creator of an agent or workflow is the `created_by` of its first version (a draft that
was never published has none); of a secret, a memory store or an API key, the column on its row; the other kinds record none.

Object ids: agents, workflows, knowledge bases, memory stores, schedules, MCP servers and API keys by their id; a secret by its name
(that is how every route and spec names it)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import Text, cast, column, null, select, table
from sqlalchemy.engine import Engine
from sqlalchemy.sql.expression import Select, TableClause



def _first_version_creator(owner: Any, versions: TableClause, key: str) -> Any:
    return (
        select(versions.c.created_by)
        .where(versions.c.tenant_id == owner.c.tenant_id, versions.c[key] == owner.c.id)
        .order_by(versions.c.version.asc()).limit(1).scalar_subquery()
    )


def _resource(
    name: str, *, id_column: str = "id", creator_column: str | None = None,
    versions: tuple[str, str] | None = None,
) -> Select:
    """`tenant_id, id, creator` of every row of one resource table."""
    names = {"tenant_id", "id", id_column, *([creator_column] if creator_column else [])}
    owner = table(name, *(column(n) for n in sorted(names)))
    if versions is not None:
        version_table = table(versions[0], *(column(n) for n in ("tenant_id", "version", "created_by", versions[1])))
        creator = _first_version_creator(owner, version_table, versions[1])
    else:
        creator = owner.c[creator_column] if creator_column else null()
    key = owner.c[id_column]
    identifier = key if id_column == "name" else cast(key, Text)
    return select(owner.c.tenant_id, identifier.label("id"), creator.label("creator"))


_QUERIES: tuple[tuple[str, Select], ...] = (
    ("agent", _resource("agents", versions=("agent_versions", "agent_id"))),
    ("workflow", _resource("workflows", versions=("workflow_versions", "workflow_id"))),
    ("knowledge_base", _resource("knowledge_bases")),
    ("memory_store", _resource("memory_stores", creator_column="created_by")),
    ("secret", _resource("tenant_secrets", id_column="name", creator_column="created_by")),
    ("schedule", _resource("workflow_schedules")),
    ("mcp_server", _resource("mcp_servers")),
    ("api_key", _resource("api_keys", creator_column="created_by")),
)


def linked_tables() -> dict[str, str]:
    """`{kind: table}` of every kind. The database records the rows of these tables in the link outbox
    (`eap_run_store.link_outbox`), by triggers a migration makes: a new kind needs them too."""
    return {kind: query.get_final_froms()[0].name for kind, query in _QUERIES}


@dataclass(frozen=True)
class CatalogRow:
    kind: str
    id: str
    tenant_id: str
    creator: str | None = None


class RunStoreCatalog:
    """`entries(tenant_id=None)`: the rows of every kind, archived and revoked ones included (their tuples stay)."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def exists(self, tenant_id: str, kind: str, resource_id: str) -> bool:
        """Whether the tenant has a resource of `kind` with that id (a secret: that name). An unknown kind has none."""
        query = dict(_QUERIES).get(kind)
        if query is None:
            return False
        tenant, identifier = query.selected_columns.tenant_id, query.selected_columns.id
        with self._engine.connect() as conn:
            found = conn.execute(query.where(tenant == tenant_id, identifier == resource_id).limit(1)).first()
        return found is not None

    def entries(self, tenant_id: str | None = None) -> list[CatalogRow]:
        rows: list[CatalogRow] = []
        with self._engine.connect() as conn:
            for kind, query in _QUERIES:
                if tenant_id is not None:
                    query = query.where(query.selected_columns.tenant_id == tenant_id)
                result = conn.execute(query.order_by(query.selected_columns.tenant_id, query.selected_columns.id))
                rows += [CatalogRow(kind, r.id, r.tenant_id, r.creator) for r in result]
        return rows
