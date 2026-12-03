"""What a hand-off to the Architect reads about agents (docs/agents/supervision.md, "Handing a problem to the
Architect"): the state of the agents it may write or wrote. Tenant-scoped, read only; built-in, archived and hand-made
(no slug) agents are never listed, since the Architect writes none of them."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from eap_run_store.agent_checks import draft_hash

_STATES = text(
    "SELECT a.id, a.slug, a.name, a.draft_spec, v.version, v.spec_hash FROM agents a LEFT JOIN LATERAL ("
    " SELECT version, spec_hash FROM agent_versions WHERE agent_id = a.id AND tenant_id = :t"
    " ORDER BY version DESC LIMIT 1) v ON true"
    " WHERE a.tenant_id = :t AND NOT a.builtin AND NOT a.archived AND a.slug IS NOT NULL"
    " AND (a.id = ANY(:refs) OR a.slug = ANY(:refs)) ORDER BY a.slug"
)


def agent_states(conn: Connection, tenant_id: str, refs: Sequence[str]) -> list[dict[str, Any]]:
    """`[{id, slug, name, published_version, draft_pending, tools}]` of the Architect-made agents named by id or slug.
    `published_version` None: never published. `draft_pending`: the draft is not what the latest version holds."""
    if not refs:
        return []
    found = []
    for row in conn.execute(_STATES, {"t": tenant_id, "refs": list(refs)}):
        spec = row.draft_spec or {}
        found.append({
            "id": str(row.id), "slug": row.slug, "name": row.name, "published_version": row.version,
            "draft_pending": row.version is None or draft_hash(row.draft_spec) != row.spec_hash,
            "tools": [*(spec.get("tools") or []),
                      *(f"{t.get('server')}/{t.get('tool')}" for t in spec.get("mcp_tools") or [])],
        })
    return found
