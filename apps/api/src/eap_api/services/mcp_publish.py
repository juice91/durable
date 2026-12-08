"""Listing the MCP servers a workflow publish names, before its transaction (`eap_run_store.mcp_publish`)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import ValidationError
from sqlalchemy.engine import Engine

from eap_api.services.mcp_connection import McpConnectionService
from eap_run_store.mcp_publish import McpListings, ServerListing, ToolListing, find_server, mcp_server_refs
from eap_schemas.mcp import mcp_tool_schema_hash
from eap_schemas.workflows import WorkflowSpec


class McpPublishListing:
    """What the servers of a spec's `mcp_tool` steps list now: the connection test's own path (outbound policy, header
    secrets, a managed server started on demand). A server that is missing or disabled is left out (the publish names
    it), and one that does not answer carries the code that says why. Called from a worker thread, never from the event
    loop (it runs its own)."""

    def __init__(self, engine: Engine, connections: McpConnectionService) -> None:
        self._engine = engine
        self._connections = connections

    def __call__(self, tenant_id: str, spec: Mapping[str, Any] | None) -> McpListings:
        try:
            refs = mcp_server_refs(WorkflowSpec.model_validate(spec))
        except ValidationError:
            return {}  # the publish names what is wrong
        return self.servers(tenant_id, refs)

    def servers(self, tenant_id: str, refs: Sequence[str]) -> McpListings:
        """The listings of the servers named by `refs` (names or ids)."""
        if not refs:
            return {}
        with self._engine.connect() as conn:
            rows = {ref: find_server(conn, tenant_id, ref) for ref in refs}
        found = {ref: (str(row.id), row.name) for ref, row in rows.items() if row is not None and row.enabled}
        return asyncio.run(self._list(tenant_id, found)) if found else {}

    async def _list(self, tenant_id: str, servers: dict[str, tuple[str, str]]) -> dict[str, ServerListing]:
        async def one(server_id: str, name: str) -> ServerListing:
            schemas, code = await self._connections.listed_tools(tenant_id, uuid.UUID(server_id))
            tools = None if schemas is None else {
                tool: ToolListing(schema, read_only, mcp_tool_schema_hash(schema, read_only))
                for tool, (schema, read_only) in schemas.items()
            }
            return ServerListing(server_id, name, tools, code)

        distinct = dict(servers.values())  # one listing per server, even when it is named by both name and id
        listed = dict(zip(distinct, await asyncio.gather(*(one(i, n) for i, n in distinct.items()))))
        return {ref: listed[server_id] for ref, (server_id, _name) in servers.items()}


__all__ = ["McpPublishListing"]
