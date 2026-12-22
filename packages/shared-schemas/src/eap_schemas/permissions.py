"""The `permissions` block of an agent or workflow spec (IAM design 3.1) and the extractor of what a spec implies (3.4).

The block says what the spec may use: secrets, knowledge bases, MCP servers and tools, HTTP hosts, agents and workflows
callable as tools, built-in tools. P0b ships the SCHEMA and a read-only extractor: nothing validates, grants or enforces a block
(that is P3). On a spec the field is omitted while absent, so every stored spec keeps its JSON and `canonical_*_hash`;
inside the block every empty list is omitted too. An empty-but-present block (`permissions: {}`) is kept: later it will
mean "the spec uses nothing".

`implied_permissions` derives, from the refs a spec actually uses (an agent's declared `secrets` among them), the block that would cover them, and names the
places it could not resolve statically (`dynamic_paths`): a secret, host or agent computed at run time. Pure: no I/O."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_serializer

from eap_schemas._omit import OmitNoneModel
from eap_schemas.http_request import HTTP_REQUEST_UNSAFE_TOOL_ID, HTTP_TOOL_IDS
from eap_schemas.secrets import is_secret_name, secret_names

MAX_ENTRIES = 200
# An agent's connections (`AgentSpec.connections`): the names set up under Settings -> Connections.
ConnectionName = Annotated[str, StringConstraints(min_length=1, max_length=100)]
MAX_AGENT_CONNECTIONS = 32


class McpPermission(OmitNoneModel):
    server: str = Field(min_length=1, max_length=100)
    tools: tuple[str, ...] = ("*",)  # ["*"] or tool names


class AgentPermission(OmitNoneModel):
    agent_id: str = Field(min_length=1, max_length=64)
    version: int | None = Field(default=None, ge=1)


class WorkflowPermission(OmitNoneModel):
    workflow_id: str = Field(min_length=1, max_length=64)
    version: int | None = Field(default=None, ge=1)


class MemoryStorePermission(OmitNoneModel):
    store_id: str = Field(min_length=1, max_length=64)
    mode: Literal["read", "read_write"] = "read"


class Permissions(OmitNoneModel):
    secrets: tuple[str, ...] = Field(default=(), max_length=MAX_ENTRIES)
    knowledge_bases: tuple[str, ...] = Field(default=(), max_length=MAX_ENTRIES)
    mcp: tuple[McpPermission, ...] = Field(default=(), max_length=MAX_ENTRIES)
    http_hosts: tuple[str, ...] = Field(default=(), max_length=MAX_ENTRIES)
    agents: tuple[AgentPermission, ...] = Field(default=(), max_length=MAX_ENTRIES)
    workflows: tuple[WorkflowPermission, ...] = Field(default=(), max_length=MAX_ENTRIES)
    tools: tuple[str, ...] = Field(default=(), max_length=MAX_ENTRIES)
    memory_stores: tuple[MemoryStorePermission, ...] = Field(default=(), max_length=MAX_ENTRIES)
    connections: tuple[str, ...] = Field(default=(), max_length=MAX_ENTRIES)  # names

    @model_serializer(mode="wrap")
    def _omit_empty(self, handler):
        data = handler(self)
        if isinstance(data, dict):
            for name in type(self).model_fields:
                if not getattr(self, name):
                    data.pop(name, None)
        return data


class ImpliedReport(BaseModel):
    """What a spec's references imply: the covering block, and where a reference is computed at run time."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    permissions: Permissions
    dynamic: bool
    dynamic_paths: tuple[str, ...] = ()
    source: Literal["implied"] = "implied"


def _walk(node: Any, path: str = ""):
    """Every (path, dict) in a JSON tree, parents before children."""
    if isinstance(node, dict):
        yield path, node
        for key, value in node.items():
            yield from _walk(value, f"{path}.{key}" if path else str(key))
    elif isinstance(node, (list, tuple)):
        for index, value in enumerate(node):
            yield from _walk(value, f"{path}[{index}]")


def _strings(node: Any, path: str = ""):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, f"{path}.{key}" if path else str(key))
    elif isinstance(node, (list, tuple)):
        for index, value in enumerate(node):
            yield from _strings(value, f"{path}[{index}]")


def _is_dynamic(value: Any) -> bool:
    """A `$ref`, `$template` or other operator object (not a literal)."""
    return isinstance(value, dict) and any(str(k).startswith("$") for k in value)


def _host_of(url: str, tool_id: str = "http.request") -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    schemes = ("https", "http") if tool_id == HTTP_REQUEST_UNSAFE_TOOL_ID else ("https",)
    if parts.scheme not in schemes or not parts.hostname:
        return None
    return parts.hostname.lower() + (f":{parts.port}" if parts.port else "")


def implied_permissions(spec: dict[str, Any], kind: Literal["agent", "workflow"]) -> ImpliedReport:
    """The block implied by the references of a stored spec (an agent's or a workflow's JSON)."""
    secrets: set[str] = set()
    kbs: list[str] = []
    mcp: dict[str, list[str]] = {}
    hosts: set[str] = set()
    agents: dict[tuple[str, int | None], None] = {}
    workflows: dict[tuple[str, int | None], None] = {}
    tools: list[str] = []
    dynamic: list[str] = []
    stores: dict[str, str] = {}
    connections: set[str] = set()

    def add_tool(name: Any) -> None:
        if isinstance(name, str) and name not in tools:
            tools.append(name)

    if kind == "agent":
        # The declared names (`AgentSpec.secrets`): what the agent passes to a tool at run time.
        secrets.update(n for n in spec.get("secrets") or [] if is_secret_name(n))
        connections.update(n for n in spec.get("connections") or [] if isinstance(n, str) and n)
        for name in spec.get("tools") or []:
            add_tool(name)
        for kb in spec.get("knowledge_bases") or []:
            if isinstance(kb, dict) and isinstance(kb.get("id"), str) and kb["id"] not in kbs:
                kbs.append(kb["id"])
        for ref in spec.get("mcp_tools") or []:
            if isinstance(ref, dict) and isinstance(ref.get("server"), str):
                bucket = mcp.setdefault(ref["server"], [])
                if isinstance(ref.get("tool"), str) and ref["tool"] not in bucket:
                    bucket.append(ref["tool"])
        for ref in spec.get("agent_tools") or []:
            if isinstance(ref, dict) and isinstance(ref.get("agent_id"), str):
                version = ref.get("version")
                agents[(ref["agent_id"], version if isinstance(version, int) and not isinstance(version, bool) else None)] = None
        memory = spec.get("memory")
        for ref in (memory.get("shared") if isinstance(memory, dict) else None) or []:
            if isinstance(ref, dict) and isinstance(ref.get("store_id"), str):
                stores[ref["store_id"]] = "read_write" if ref.get("mode") == "read_write" else "read"
        for ref in spec.get("workflow_tools") or []:
            if isinstance(ref, dict) and isinstance(ref.get("workflow_id"), str):
                version = ref.get("version")
                workflows[(ref["workflow_id"], version if isinstance(version, int) and not isinstance(version, bool) else None)] = None
    else:
        for path, step in _walk(spec.get("steps"), "steps"):
            step_type = step.get("type")
            if step_type == "agent":
                agent_id = step.get("agent_id")
                if isinstance(agent_id, str):
                    version = step.get("version")
                    agents[(agent_id, version if isinstance(version, int) and not isinstance(version, bool) else None)] = None
                elif agent_id is not None:
                    dynamic.append(f"{path}.agent_id")
            elif step_type == "mcp_tool":
                if isinstance(step.get("server"), str):
                    bucket = mcp.setdefault(step["server"], [])
                    if isinstance(step.get("tool"), str) and step["tool"] not in bucket:
                        bucket.append(step["tool"])
            elif step_type == "tool":
                tool_id = step.get("tool_id")
                add_tool(tool_id)
                if tool_id in HTTP_TOOL_IDS:
                    args = step.get("input") if isinstance(step.get("input"), dict) else {}
                    connection = args.get("connection")
                    if isinstance(connection, str) and connection:
                        connections.add(connection)
                    elif _is_dynamic(connection):
                        dynamic.append(f"{path}.input.connection")
                    url = args.get("url")
                    if isinstance(url, str):
                        host = _host_of(url, tool_id)
                        if host is None:
                            dynamic.append(f"{path}.input.url")
                        else:
                            hosts.add(host)
                    elif url is not None or _is_dynamic(args.get("url")):
                        dynamic.append(f"{path}.input.url")

    # Secret refs: an exact `secret:<name>` string, or one embedded in a header value, anywhere in the spec but not in
    # prose fields (an agent's instructions and a workflow's description never resolve a secret).
    for path, text in _strings({k: v for k, v in spec.items() if k not in ("instructions", "description")}):
        secrets.update(secret_names(text, embedded=True))
    # A computed secret reference: `$template` that builds a `secret:` prefix at run time.
    for path, node in _walk(spec):
        template = node.get("$template")
        if isinstance(template, str) and re.search(r"secret:\{", template):
            dynamic.append(path)

    permissions = Permissions(
        secrets=tuple(sorted(secrets)),
        knowledge_bases=tuple(kbs),
        mcp=tuple(McpPermission(server=server, tools=tuple(names) or ("*",)) for server, names in sorted(mcp.items())),
        http_hosts=tuple(sorted(hosts)),
        agents=tuple(AgentPermission(agent_id=a, version=v) for a, v in agents),
        workflows=tuple(WorkflowPermission(workflow_id=w, version=v) for w, v in workflows),
        tools=tuple(tools),
        memory_stores=tuple(MemoryStorePermission(store_id=s, mode=m) for s, m in sorted(stores.items())),
        connections=tuple(sorted(connections)),
    )
    return ImpliedReport(permissions=permissions, dynamic=bool(dynamic), dynamic_paths=tuple(dynamic))


WARNING_SECRET_ONLY_IN_INSTRUCTIONS = "secret_only_in_instructions"
WARNING_SECRET_NOT_FOUND = "secret_not_found"
WARNING_SECRET_RESERVED = "secret_reserved"


def secret_warnings(
    spec: dict[str, Any], *, existing: set[str], reserved: set[str], granted: set[str] | None,
    covered: tuple[str, ...] = (),
) -> list[dict[str, str]]:
    """Warnings (`{code, path, message}`, names only) about the secrets an agent spec uses or names. `existing` and
    `reserved`: the tenant's secret names, and those kept for an OAuth client. `granted`: the names the agent already
    holds, None when nothing keeps or enforces grants (then nothing would be refused, so prose is not warned about).
    `covered`: names a publish grants for a reason outside the spec (its workflow tools')."""
    spec = spec if isinstance(spec, dict) else {}
    declared = set(spec.get("secrets") or ())
    used = set(implied_permissions(spec, "agent").permissions.secrets)
    found: list[dict[str, str]] = []

    def warn(code: str, path: str, message: str) -> None:
        found.append({"code": code, "path": path, "message": message})

    def reserved_message(name: str) -> str:
        return (f"Secret `{name}` is the client secret of an OAuth client, so nothing may be granted it and a call that "
                "uses it will be refused. Use another secret.")

    for name in sorted(used):
        path = f"secrets.{name}" if name in declared else f"refs.{name}"
        if name not in existing:
            tail = "" if granted is None else " Nothing was granted for it: create it, then publish again."
            warn(WARNING_SECRET_NOT_FOUND, path, f"Secret `{name}` does not exist yet.{tail}")
        elif name in reserved:
            warn(WARNING_SECRET_RESERVED, path, reserved_message(name))
    if granted is None:
        return found
    text = spec.get("instructions")
    # A sentence may end right after the name ("use secret:token."): the dot belongs to the name only if one exists so.
    named = {n if n in existing else n.rstrip(".-") for n in secret_names(text, embedded=True)} if text else set()
    for name in sorted(named - used - set(covered) - granted):
        path = f"instructions.{name}"
        if name in reserved:
            warn(WARNING_SECRET_RESERVED, path, reserved_message(name))
        else:
            warn(WARNING_SECRET_ONLY_IN_INSTRUCTIONS, path, (
                f"The instructions name secret `{name}`, but this agent has no access to it, so a call that uses it "
                "will be refused. Add it to the agent's secrets."))
    return found


@dataclass(frozen=True)
class GrantUses:
    """What a spec uses that an admin must authorise (agent-bound grants): MCP servers and connections by name, literal
    `secret:` names and an agent's shared memory stores as (store id, mode). `dynamic` is true when some reference is computed
    at run time (only the static part is listed)."""

    mcp_servers: tuple[str, ...] = ()
    secrets: tuple[str, ...] = ()
    dynamic: bool = False
    memory_stores: tuple[tuple[str, str], ...] = ()
    connections: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.mcp_servers or self.secrets or self.memory_stores or self.connections)


def grant_uses(spec: dict[str, Any], kind: Literal["agent", "workflow"]) -> GrantUses:
    """The MCP servers, secrets, connections and memory stores a stored spec uses, from the same extractor the implied-permissions report runs (so the
    publish check, the migration report and the report endpoint cannot drift)."""
    report = implied_permissions(spec if isinstance(spec, dict) else {}, kind)
    return GrantUses(
        mcp_servers=tuple(sorted({m.server for m in report.permissions.mcp})),
        secrets=tuple(report.permissions.secrets),
        dynamic=report.dynamic,
        memory_stores=tuple((m.store_id, m.mode) for m in report.permissions.memory_stores),
        connections=report.permissions.connections,
    )


__all__ = [
    "AgentPermission", "ConnectionName", "GrantUses", "MAX_AGENT_CONNECTIONS", "ImpliedReport", "McpPermission", "MemoryStorePermission", "Permissions", "WorkflowPermission", "grant_uses",
    "implied_permissions", "secret_warnings", "WARNING_SECRET_NOT_FOUND", "WARNING_SECRET_ONLY_IN_INSTRUCTIONS",
    "WARNING_SECRET_RESERVED",
]
