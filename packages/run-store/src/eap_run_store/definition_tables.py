"""The agent and workflow tables as SQLAlchemy constructs, for statements whose table depends on the kind of
definition: the name then comes from a construct, never from the statement's text.

Only the columns those statements name are listed; the migrations own the schema (the ORM models live with the
API)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Boolean, DateTime, Integer, String, column, table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql.expression import TableClause


def _definition(name: str, *extra) -> TableClause:
    return table(
        name,
        column("id", String), column("tenant_id", String), column("slug", String), column("name", String),
        column("draft_spec", JSONB), column("archived", Boolean), column("revision", Integer),
        column("created_at", DateTime(timezone=True)), column("updated_at", DateTime(timezone=True)),
        *extra,
    )


def _versions(name: str, owner: str) -> TableClause:
    return table(
        name,
        column("tenant_id", String), column(owner, String), column("version", Integer), column("spec", JSONB),
        column("spec_hash", String), column("created_via", String), column("created_at", DateTime(timezone=True)),
    )


AGENTS = _definition("agents", column("builtin", Boolean))
WORKFLOWS = _definition("workflows")
AGENT_VERSIONS = _versions("agent_versions", "agent_id")
WORKFLOW_VERSIONS = _versions("workflow_versions", "workflow_id")


@dataclass(frozen=True)
class DefinitionTables:
    """One kind of definition. `owner` names the column of `versions` that refers to the definition."""

    definitions: TableClause
    versions: TableClause
    owner: str


BY_KIND = {
    "agent": DefinitionTables(AGENTS, AGENT_VERSIONS, "agent_id"),
    "workflow": DefinitionTables(WORKFLOWS, WORKFLOW_VERSIONS, "workflow_id"),
}

__all__ = ["AGENTS", "AGENT_VERSIONS", "BY_KIND", "WORKFLOWS", "WORKFLOW_VERSIONS", "DefinitionTables"]
