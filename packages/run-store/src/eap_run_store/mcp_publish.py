"""Publishing `mcp_tool` steps: which server a step names, what that server listed, and the pin the version records.

The platform keeps no copy of a tenant server's tool list, so publish and restore are given what was listed just now
(`McpListings`, made by the caller before its transaction: no server is asked while rows are locked). Without a
listing for a server, a step that names it cannot be published. Messages name steps, servers, tools, paths and schema
keywords, never a value."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from eap_schemas.workflows import McpToolStep, WorkflowSpec, drop_pins, input_markers, mcp_tool_steps
from sqlalchemy import Row, text
from sqlalchemy.engine import Connection

from eap_run_store.sub_workflows import input_errors


@dataclass(frozen=True)
class ToolListing:
    """One tool as its server listed it: the input schema (as sent, nothing redacted), whether it declares itself
    read-only, and `eap_schemas.mcp.mcp_tool_schema_hash` of the two."""

    input_schema: dict[str, Any]
    read_only: bool
    schema_hash: str


@dataclass(frozen=True)
class ServerListing:
    """What one server answered. `tools` is None when it could not be listed (`error_code` says why)."""

    server_id: str
    name: str
    tools: Mapping[str, ToolListing] | None
    error_code: str | None = None


# Keyed by what the step wrote in `server` (a name or an id).
McpListings = Mapping[str, ServerListing]

_BY_NAME = text("SELECT id, name, enabled FROM mcp_servers WHERE tenant_id = :t AND name = :ref")
_BY_ID = text("SELECT id, name, enabled FROM mcp_servers WHERE tenant_id = :t AND id = :ref")


def find_server(conn: Connection, tenant_id: str, ref: str) -> Row | None:
    """The tenant's server (id, name, enabled) a step names: by name, else by id."""
    row = conn.execute(_BY_NAME, {"t": tenant_id, "ref": ref}).first()
    if row is not None:
        return row
    try:
        server_id = str(UUID(ref))
    except ValueError:
        return None
    return conn.execute(_BY_ID, {"t": tenant_id, "ref": server_id}).first()


def mcp_server_refs(spec: WorkflowSpec) -> list[str]:
    """The servers the spec's steps name, each once, in spec order: what a publish has to list."""
    return list(dict.fromkeys(step.server for step in mcp_tool_steps(spec) if step.server is not None))


def server_problems(conn: Connection, spec: WorkflowSpec, tenant_id: str) -> list[str]:
    """What the database alone can say about each step's server (checked at publish and at run start). A step with a
    pin is looked up by the server row it was published for, so renaming a server breaks nothing."""
    problems: list[str] = []
    for step in mcp_tool_steps(spec):
        if step.server is None:
            problems.append(f"step '{step.id}': no MCP server is chosen; choose one before publishing")
            continue
        ref = step.server if step.pin is None else str(step.pin.server_id)
        row = find_server(conn, tenant_id, ref)
        if row is None:
            problems.append(f"step '{step.id}': MCP server '{step.server}' was not found")
        elif not row.enabled:
            problems.append(f"step '{step.id}': MCP server '{step.server}' is disabled")
    return problems


def _argument_problems(step: McpToolStep, schema: dict[str, Any]) -> list[str]:
    """The step's input validated as written. An error at or under a `$ref` / `$template` marker, or about a value
    that holds one, is skipped (known only when the step runs). A schema that cannot be applied checks nothing here:
    the server decides."""
    marked = [(field, *path) for field, value in step.input.items() for path, _k, _p in input_markers(value)]
    problems: list[str] = []
    for path, keyword in input_errors(schema, step.input):
        if keyword == "invalid_schema" or any(path[: len(m)] == m for m in marked):
            continue
        if keyword not in ("required", "additionalProperties") and any(m[: len(path)] == path for m in marked):
            continue
        where = ".".join(str(part) for part in path)
        what = f"input '{where}'" if where else "input"
        problems.append(
            f"step '{step.id}': {what} does not match the input schema of tool '{step.tool}' (its '{keyword}' keyword)"
        )
    return list(dict.fromkeys(problems))


def listing_problems(
    conn: Connection, spec: WorkflowSpec, tenant_id: str, listings: McpListings | None
) -> list[str]:
    """What publish refuses given what the servers listed. Steps `server_problems` already refuses are left out."""
    problems: list[str] = []
    for step in mcp_tool_steps(spec):
        if step.server is None:
            continue
        row = find_server(conn, tenant_id, step.server)
        if row is None or not row.enabled:
            continue
        listing = (listings or {}).get(step.server)
        about = f"step '{step.id}':"
        if listing is None:
            problems.append(f"{about} the tools of MCP server '{step.server}' were not listed")
        elif listing.server_id != str(row.id):
            problems.append(f"{about} MCP server '{step.server}' changed while publishing; publish again")
        elif listing.tools is None:
            code = listing.error_code or "unavailable"
            problems.append(f"{about} the tools of MCP server '{step.server}' could not be listed ({code})")
        elif step.tool not in listing.tools:
            problems.append(f"{about} MCP server '{step.server}' has no tool '{step.tool}'")
        else:
            problems += _argument_problems(step, listing.tools[step.tool].input_schema)
    return problems


def with_pins(spec: WorkflowSpec, listings: McpListings | None) -> WorkflowSpec:
    """`spec` with every `mcp_tool` step stamped with what was listed (whatever pin it held is gone). Call it only
    after `listing_problems` found nothing."""
    if not mcp_tool_steps(spec):
        return spec
    data = spec.model_dump(mode="json")

    def stamp(steps: list[dict[str, Any]]) -> None:
        for step in steps:
            if step["type"] == "mcp_tool":
                listing = (listings or {})[step["server"]]
                found = listing.tools[step["tool"]]  # type: ignore[index]
                step["pin"] = {
                    "server_id": listing.server_id, "schema_hash": found.schema_hash, "read_only": found.read_only,
                }
            if step.get("body"):
                stamp(step["body"]["steps"])

    stamp(data["steps"])
    return WorkflowSpec.model_validate(data)


def without_pins(spec: WorkflowSpec) -> WorkflowSpec:
    """`spec` as an author wrote it: no pin."""
    if not any(step.pin is not None for step in mcp_tool_steps(spec)):
        return spec
    data = spec.model_dump(mode="json")
    drop_pins(data["steps"])
    return WorkflowSpec.model_validate(data)


def pins_of(spec: dict[str, Any] | None) -> dict[str, Any]:
    """`{step id: pin}` of a stored spec: what two versions with the same spec hash can still differ in."""
    found: dict[str, Any] = {}
    pending = list((spec or {}).get("steps") or ())
    while pending:
        step = pending.pop()
        if step.get("type") == "mcp_tool":
            found[step["id"]] = step.get("pin")
        pending += (step.get("body") or {}).get("steps") or ()
    return found


__all__ = [
    "McpListings", "ServerListing", "ToolListing", "find_server", "listing_problems", "mcp_server_refs", "pins_of",
    "server_problems", "with_pins", "without_pins",
]
