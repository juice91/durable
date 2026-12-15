"""The Architect's MCP server tools: find, install, connect and switch the tenant's MCP servers.

Reads (`architect.list_mcp_catalog`, `architect.list_mcp_servers`) need no approval. The writes
(`architect.install_mcp_server`, `connect_mcp_server`, `set_mcp_server_state`) are in
`ARCHITECT_GATED_TOOL_IDS`: every call waits for a person.

No MCP logic lives here: every operation is a control-plane tool the API serves with the services Studio and the REST
routes use, called as the Architect's run (`eap_worker.control_bridge`), so the requesting person's rights, the tenant,
the outbound policy and the secret rules are the API's. `mcp.server.install` and `mcp.server.runtime` are the tools
external clients use; `mcp.server.connect` and `mcp.server.set_enabled` are the Architect's own. A secret value is
never read or passed on: a call names secrets as `secret:<name>`, and the API refuses a value.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from dbos import DBOS
from sqlalchemy import text
from sqlalchemy.engine import Engine

from eap_run_store import ApiKeyStore, RunStore
from eap_run_store.mcp_catalog import CatalogStore
from eap_schemas.secrets import secret_names
from eap_worker import architect_allowlist
from eap_worker import control_bridge as bridge
from eap_worker.preflight import Preflight, refused

log = logging.getLogger("eap_worker.architect_mcp")

GATED_IDS = (
    "architect.install_mcp_server",
    "architect.connect_mcp_server",
    "architect.set_mcp_server_state",
)
RUNTIME_ACTIONS = ("start", "stop", "restart")
STATE_ACTIONS = ("enable", "disable", *RUNTIME_ACTIONS)
SERVER_PAGE = 20
MAX_TOOLS_PER_SERVER = 60
CATALOG_PAGE, MAX_CATALOG_PAGE = 10, 20
MAX_ENV_VARIABLES = 20
MAX_NAMES_ON_CARD = 20
# The control plane's catalog page is summarised here before the model sees it.
_MAX_CATALOG_BYTES = 2 * 1024 * 1024
_RESULT_MARGIN = 1024
NEXT_STEP = (
    "Call architect.list_mcp_servers to see its state and tools (a managed server may take a moment to start), "
    "then add the tools the person asked for to a draft with save_agent or save_workflow."
)


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _cut(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    flat = " ".join(value.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


# --------------------------------------------------------------------------------------------- reads


def _catalog_entry(item: dict[str, Any]) -> dict[str, Any]:
    packages = []
    for index, package in enumerate(item.get("packages") or []):
        declared = package.get("environment_variables") or []
        shown = {
            "package_index": index,
            "registry_type": package.get("registry_type"),
            "identifier": _cut(package.get("identifier"), 200),
            "version": package.get("version"),
            "env": [
                {"name": v.get("name"), "required": bool(v.get("required")), "secret": bool(v.get("secret")),
                 **({"description": d} if (d := _cut(v.get("description"), 80)) else {})}
                for v in declared[:MAX_ENV_VARIABLES]
            ],
        }
        if len(declared) > MAX_ENV_VARIABLES:
            shown["env_omitted"] = len(declared) - MAX_ENV_VARIABLES
        packages.append(shown)
    return {
        "name": item.get("name"),
        "title": _cut(item.get("title"), 100),
        "description": _cut(item.get("description"), 240),
        "version": item.get("version"),
        "status": item.get("status"),
        "source": item.get("source"),
        "packages": packages[:3],
        "remotes": [
            {"remote_index": i, "type": r.get("type"), "url": _cut(r.get("url"), 300)}
            for i, r in enumerate((item.get("remotes") or [])[:3])
        ],
    }


async def list_mcp_catalog(
    tenant_id: str, run_id: str, query: str | None = None, source: str | None = None, after: str | None = None,
    limit: int = CATALOG_PAGE,
) -> dict[str, Any]:
    """A page of the MCP catalog (`mcp.catalog.search`), cut to what choosing and installing an entry needs."""
    args = {k: v for k, v in (("query", query), ("source", source), ("after", after)) if v}
    args["limit"] = max(1, min(limit, MAX_CATALOG_PAGE))
    while True:
        answer = await bridge.call_control(
            tenant_id, run_id, "mcp.catalog.search", args, max_bytes=_MAX_CATALOG_BYTES)
        if not answer.get("truncated") or args["limit"] == 1:
            break
        args["limit"] //= 2  # the control plane bounds its answers: ask for a shorter page
    if "items" not in answer:
        return answer
    out: dict[str, Any] = {"entries": [], "next_after": answer.get("next_after")}
    room = bridge.MAX_RESULT_BYTES - _RESULT_MARGIN
    for item in answer["items"]:
        shown = _catalog_entry(item)
        room -= len(json.dumps(shown, default=str).encode()) + 2
        if room < 0 and out["entries"]:
            out["next_after"] = out["entries"][-1]["name"]  # the rest comes with the next page
            break
        out["entries"].append(shown)
    return out


_SERVER_KEYS = (
    "id", "name", "runtime", "enabled", "runtime_state", "runtime_error", "catalog_name", "url", "header_names",
    "env_names", "last_status", "last_error_code",
)


def _not_probed(server: dict[str, Any]) -> str | None:
    """Why this server is not asked for its tools: a listing never starts what a person switched off or what failed."""
    if not server.get("enabled"):
        return "disabled: its tools cannot be listed or granted until it is enabled"
    if server.get("runtime") == "managed" and server.get("runtime_state") in ("stopped", "stopping", "failed"):
        return f"the runtime is {server.get('runtime_state')}: start it to list its tools"
    return None


async def list_mcp_servers(engine: Engine, tenant_id: str, run_id: str, offset: int = 0) -> dict[str, Any]:
    """The tenant's servers the person may see (`mcp.server.list`), enabled or not, with the tools a live
    `tools/list` returns for the ones that are on."""
    offset = max(offset, 0)
    answer = await bridge.call_control(
        tenant_id, run_id, "mcp.server.list", {"limit": SERVER_PAGE, "offset": offset}, max_bytes=_MAX_CATALOG_BYTES)
    if "items" not in answer:
        return answer
    servers = [{k: item.get(k) for k in _SERVER_KEYS} for item in answer["items"]]
    notes = {s["name"]: _not_probed(s) for s in servers}
    probe = [name for name, note in notes.items() if note is None]
    found = await architect_allowlist.discover_mcp_tools(engine, tenant_id, probe) if probe else {}
    for server in servers:
        tools = list(found.get(server["name"], ()))
        server["tools"] = tools[:MAX_TOOLS_PER_SERVER]
        if len(tools) > MAX_TOOLS_PER_SERVER:
            server["tools_omitted"] = len(tools) - MAX_TOOLS_PER_SERVER
        note = notes[server["name"]]
        if note is None and not tools:
            note = "no tools listed: the server did not answer (it may still be starting) or offers none"
        if note is not None:
            server["tools_note"] = note
    total = answer.get("total", offset + len(servers))
    end = offset + len(servers)
    return {"servers": servers, "total": total, "next_offset": end if servers and end < total else None}


# --------------------------------------------------------------------------------------------- writes
# Sync (they run inside the side-effect store, in a worker thread); each is one control call as the Architect's run.


def _call(tenant_id: str, run_id: str | None, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if not run_id:
        return _error("control_unavailable", "this call needs a run")
    return asyncio.run(bridge.call_control(tenant_id, run_id, name, args))


def install_mcp_server_sync(
    engine: Engine, tenant_id: str, catalog_name: str, version: str, package_index: int | None = None,
    remote_index: int | None = None, name: str | None = None, env: dict[str, str] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    entry = CatalogStore(engine).get(catalog_name)
    if entry is None:
        return _error("not_found", "The catalog has no entry of that name; only a catalog entry can be installed.")
    if entry.version != version:
        return _error(
            "catalog_changed",
            f"The catalog entry is at version {entry.version!r}, not the {version!r} that was approved. Search the "
            "catalog again and ask for approval of what it holds now.",
        )
    args: dict[str, Any] = {"catalog_name": catalog_name}
    for key, value in (("package_index", package_index), ("remote_index", remote_index), ("name", name), ("env", env)):
        if value is not None and value != {}:
            args[key] = value
    result = _call(tenant_id, run_id, "mcp.server.install", args)
    if "error" in result:
        return result
    log.info("architect.install_mcp_server tenant=%s run=%s entry=%s", tenant_id, run_id, catalog_name)
    return {"status": "installed", "server": result, "next": NEXT_STEP}


def connect_mcp_server_sync(
    engine: Engine, tenant_id: str, name: str, url: str, headers: dict[str, str] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    args: dict[str, Any] = {"name": name, "url": url}
    if headers:
        args["headers"] = headers
    result = _call(tenant_id, run_id, "mcp.server.connect", args)
    if "error" in result:
        return result
    log.info("architect.connect_mcp_server tenant=%s run=%s server=%s", tenant_id, run_id, result.get("id"))
    return {"status": "connected", "server": result, "next": NEXT_STEP}


_FIND_SERVER = text(
    "SELECT id, name, url, enabled, runtime FROM mcp_servers WHERE tenant_id = :t AND (name = :s OR id = :s) "
    "ORDER BY (id = :s) DESC LIMIT 1"
)


def _find_server(engine: Engine, tenant_id: str, server: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(_FIND_SERVER, {"t": tenant_id, "s": server}).first()


def set_mcp_server_state_sync(
    engine: Engine, tenant_id: str, server: str, action: str, run_id: str | None = None
) -> dict[str, Any]:
    """enable | disable | start | stop | restart one server of the tenant, named by its name or id."""
    if action not in STATE_ACTIONS:
        return _error("invalid_action", f"action must be one of: {', '.join(STATE_ACTIONS)}.")
    row = _find_server(engine, tenant_id, server)
    if row is None:
        return _error("not_found", f"The tenant has no MCP server {server!r}.")
    if action in RUNTIME_ACTIONS:
        result = _call(tenant_id, run_id, "mcp.server.runtime", {"server_id": str(row.id), "action": action})
        key = "runtime"
    else:
        result = _call(
            tenant_id, run_id, "mcp.server.set_enabled", {"server_id": str(row.id), "enabled": action == "enable"})
        key = "server"
    if "error" in result:
        return result
    log.info("architect.set_mcp_server_state tenant=%s run=%s server=%s action=%s", tenant_id, run_id, row.id, action)
    return {"status": "done", "action": action, "name": row.name, key: result}


# ------------------------------------------------------------------------------------ approval cards
# A card names what is installed or connected, the package or URL, the variable and header names and every secret the
# call uses. It never repeats a value: not an env value, not a header value, not a URL's user info or query.


def _names(values: Any) -> list[str]:
    if not isinstance(values, dict):
        return []
    return sorted(str(k)[:128] for k in values)[:MAX_NAMES_ON_CARD]


def _secrets_used(values: Any) -> str:
    found = secret_names(values, embedded=True) if isinstance(values, dict) else []
    return ", ".join(f"secret:{n}" for n in found) if found else "none"


def safe_url(url: Any) -> str:
    """The URL without user info, query or fragment (where a credential could sit)."""
    if not isinstance(url, str):
        return "(no URL)"
    try:
        parts = urlsplit(url)
        host = parts.netloc.rsplit("@", 1)[-1]
    except ValueError:
        return "(an unreadable URL)"
    if not parts.scheme or not host:
        return "(not a URL)"
    return f"{parts.scheme}://{host}{parts.path}"[:300]


def pure_summary(tool_id: str, args: dict[str, Any]) -> str:
    """The summary from the arguments alone (the registry's summariser)."""
    if tool_id == "architect.install_mcp_server":
        env = args.get("env")
        variables = ", ".join(_names(env)) or "none"
        label = f" as {args.get('name')!r}" if args.get("name") else ""
        return (
            f"Install the MCP catalog entry {args.get('catalog_name')!r} (version {args.get('version')!r}){label} "
            f"for the tenant. Environment variables: {variables}. Secrets used: {_secrets_used(env)}."
        )
    if tool_id == "architect.connect_mcp_server":
        headers = args.get("headers")
        sent = ", ".join(_names(headers)) or "none"
        return (
            f"Connect the remote MCP server {args.get('name')!r} at {safe_url(args.get('url'))}. Headers: {sent}. "
            f"Secrets sent to that address: {_secrets_used(headers)}."
        )
    verb = str(args.get("action") or "change").capitalize()
    return f"{verb} the MCP server {args.get('server')!r}."


class _Refused(Exception):
    def __init__(self, code: str, message: str, fix: str, facts: list[str] | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.fix, self.facts = code, message, fix, facts or []


_FIX_ENTRY = "Search the catalog again (list_mcp_catalog) and pass the name, version and index of an entry it lists."


def _install_facts(engine: Engine, args: dict[str, Any]) -> list[str]:
    name = args.get("catalog_name")
    entry = CatalogStore(engine).get(name) if isinstance(name, str) else None
    if entry is None:
        raise _Refused("catalog_entry_not_found", "the catalog has no entry of that name.", _FIX_ENTRY)
    if entry.version != args.get("version"):
        raise _Refused("catalog_changed", f"the catalog entry is now at version {entry.version!r}.", _FIX_ENTRY)
    package_index, remote_index = args.get("package_index"), args.get("remote_index")
    as_remote = remote_index is not None or (package_index is None and not entry.packages)
    items: Any = entry.remotes if as_remote else entry.packages
    index = (remote_index if as_remote else package_index) or 0
    if not isinstance(index, int) or not 0 <= index < len(items):
        raise _Refused("invalid_arguments", "the entry has no such package or remote.", _FIX_ENTRY)
    env = args.get("env") if isinstance(args.get("env"), dict) else {}
    if as_remote:
        remote = items[index]
        return [f"Registers the remote server at {safe_url(remote.get('url'))}; nothing is run on the platform."]
    package = items[index]
    facts = [
        f"Runs the {package.registry_type} package {package.identifier!r} (version "
        f"{package.version or 'pinned in its name'!s}) as a server managed by the platform and starts it."
    ]
    bad = sorted(
        v.name for v in package.environment_variables
        if v.secret and v.name in env and not str(env[v.name]).startswith("secret:")
    )
    if bad:
        raise _Refused(
            "secret_reference_required", f"{', '.join(bad)} must be a secret:<name> reference.",
            "Ask for each value with secrets.request and pass secret:<name> instead of the value.", facts,
        )
    return facts


def _connect_facts(args: dict[str, Any]) -> list[str]:
    url = args.get("url")
    headers = args.get("headers") if isinstance(args.get("headers"), dict) else {}
    if not isinstance(url, str) or safe_url(url) != url or not url.startswith("https://"):
        raise _Refused(
            "invalid_url", "the URL must be plain https, without user info, query or fragment.",
            "Pass the plain https URL; a credential goes into a header as secret:<name>.",
        )
    if any("secret:" not in str(v) for v in headers.values()):
        raise _Refused(
            "secret_reference_required", "every header value must be a secret:<name> reference.",
            "Ask for each value with secrets.request and pass secret:<name> instead of the value.",
        )
    return ["Its tools become available to grant; nothing is run on the platform."]


def _state_facts(engine: Engine, tenant_id: str, args: dict[str, Any]) -> list[str]:
    server = args.get("server")
    row = _find_server(engine, tenant_id, server) if isinstance(server, str) else None
    if row is None:
        raise _Refused(
            "not_found", "the tenant has no such MCP server.", "Check the name with list_mcp_servers, then call again.")
    where = safe_url(row.url) if row.url else "managed by the platform"
    state = "enabled" if row.enabled else "disabled"
    return [f"Server {row.name!r} ({where}) is {state} now."]


def _started_without_manage(engine: Engine, tenant_id: str) -> bool:
    """Whether a key without `manage` started the run asking (a connected chat product's is one). The control tools
    behind the three writes need `manage`, so such a call could only fail after its card was approved. The run is the
    workflow this preflight's step belongs to."""
    if DBOS.workflow_id is None:
        return False
    actor = RunStore(engine).get_run_actor(tenant_id, UUID(DBOS.workflow_id))
    if actor is None or actor.key_id is None:
        return False
    key = ApiKeyStore(engine).get(tenant_id, actor.key_id)
    return key is not None and "manage" not in key.scopes


def approval_preflight(engine: Engine, tenant_id: str, tool_id: str, args: dict[str, Any]) -> Preflight:
    """`pure_summary` with the facts read now (blocking): the package or remote of the catalog entry, the URL of the
    server whose state changes, and what the call would be refused for."""
    base = pure_summary(tool_id, args)
    try:
        if _started_without_manage(engine, tenant_id):
            raise _Refused(
                "studio_only", "MCP servers are added and changed in Studio, not from this chat.",
                "Do not call this again. Tell the person to make the change in Studio, and offer to go on once it is done.",
            )
        if tool_id == "architect.install_mcp_server":
            facts = _install_facts(engine, args)
        elif tool_id == "architect.connect_mcp_server":
            facts = _connect_facts(args)
        else:
            facts = _state_facts(engine, tenant_id, args)
    except _Refused as no:
        summary = " ".join([base, *no.facts, f"It would be refused: {no.message}"])
        return refused(summary, no.code, no.message, no.fix)
    except Exception:  # noqa: BLE001 - a summary is a courtesy; the pure one stands
        log.warning("architect approval summary failed tool=%s", tool_id, exc_info=True)
        return Preflight(base)
    return Preflight(" ".join([base, *facts]))


__all__ = [
    "GATED_IDS",
    "approval_preflight",
    "connect_mcp_server_sync",
    "install_mcp_server_sync",
    "list_mcp_catalog",
    "list_mcp_servers",
    "pure_summary",
    "set_mcp_server_state_sync",
]
