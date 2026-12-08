"""What the tenant's MCP servers list right now, for publishing `mcp_tool` steps from the worker (the Architect's
publish and restore, and their approval dry run).

The API lists with its connection test's code; here the agent runtime's transport is used (eap_worker.mcp: outbound
policy, header secrets, caps, managed servers started on demand). Both hash the same two things
(`eap_schemas.mcp.mcp_tool_schema_hash` of the input schema as sent and the read-only hint)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import anyio
from eap_observability import log_failure
from eap_run_store.mcp_publish import McpListings, ServerListing, ToolListing, find_server, mcp_server_refs
from eap_schemas import McpToolRef
from eap_schemas.mcp import mcp_tool_schema_hash
from eap_schemas.workflows import WorkflowSpec, mcp_tool_steps
from eap_secrets.outbound import OutboundPolicy
from sqlalchemy.engine import Engine

from eap_worker.mcp import McpToolUnavailable, _session, ensure_managed_running, failure_code, load_servers, timeout_s

log = logging.getLogger("eap_worker.mcp")


def pinnable(tool: Any) -> ToolListing:
    """One listed tool as a publish records it."""
    schema = tool.input_schema if isinstance(tool.input_schema, dict) else {}
    read_only = getattr(tool.annotations, "read_only_hint", None) is True
    return ToolListing(schema, read_only, mcp_tool_schema_hash(schema, read_only))


async def _list(engine: Engine, tenant_id: str, name: str, tool: str) -> tuple[dict[str, ToolListing] | None, str | None]:
    statuses: list[int] = []
    try:
        conn = (await asyncio.to_thread(load_servers, engine, tenant_id, [McpToolRef(server=name, tool=tool)]))[name]
        await ensure_managed_running(engine, tenant_id, conn, tool)
        timeout = timeout_s()
        with anyio.fail_after(timeout):
            async with _session(conn, OutboundPolicy.from_env(), timeout, statuses) as client:
                return {t.name: pinnable(t) for t in await client.list_tools()}, None
    except McpToolUnavailable as exc:
        return None, exc.code
    except Exception as exc:  # noqa: BLE001 - reduced to a stable code
        code = failure_code(exc, statuses[0] if statuses else None)
        log_failure(log, "mcp tool listing failed", exc, code=code, tenant_id=tenant_id, server=name)
        return None, code


def mcp_listings(engine: Engine, tenant_id: str, spec: WorkflowSpec) -> McpListings:
    """A listing for every server the spec's `mcp_tool` steps name that is registered and enabled (blocking: call
    it from a thread, before the publish transaction)."""
    found: dict[str, ServerListing] = {}
    for ref in mcp_server_refs(spec):
        with engine.connect() as conn:
            row = find_server(conn, tenant_id, ref)
        if row is None or not row.enabled:
            continue  # publish says so from the database alone
        tool = next(s.tool for s in mcp_tool_steps(spec) if s.server == ref)
        tools, code = asyncio.run(_list(engine, tenant_id, row.name, tool))
        found[ref] = ServerListing(str(row.id), row.name, tools, code)
    return found


__all__ = ["mcp_listings", "pinnable"]
