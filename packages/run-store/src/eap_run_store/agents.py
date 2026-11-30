"""Tenant-scoped reads of agent definitions."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection

# The spec that runs is the newest published version's; an agent that has none is read from its draft.
_BOT_IDS = text(
    "SELECT a.id FROM agents a LEFT JOIN LATERAL ("
    "SELECT v.spec FROM agent_versions v WHERE v.tenant_id = :t AND v.agent_id = a.id ORDER BY v.version DESC LIMIT 1"
    ") latest ON true "
    "WHERE a.tenant_id = :t AND a.archived = :archived "
    "AND jsonb_typeof(COALESCE(latest.spec, a.draft_spec) -> 'bot') = 'object'"
)


def bot_agent_ids(conn: Connection, tenant_id: str, *, archived: bool) -> set[str]:
    """The tenant's Bots (active, or with `archived` the archived ones): the agents whose spec that runs has a `bot`
    section (eap_schemas.bot)."""
    return {str(i) for i in conn.execute(_BOT_IDS, {"t": tenant_id, "archived": archived}).scalars()}
