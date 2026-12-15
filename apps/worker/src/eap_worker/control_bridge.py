"""The Architect's bridge to the platform's MCP control plane (`control__*` tools, `platform.list_capabilities`).

The control plane (`eap_api.mcp_control`, 40+ tools: test suites, scorers, eval runs, schedules, knowledge base
sources, MCP servers, ...) is what external agents drive over MCP. The Architect used to know only a
hand-written subset; this module lets it find and use every control tool itself.

The seam. The handlers live in the API process and take the API's `Ctx`; the worker runs Architect tools. So
the worker calls the API's own MCP endpoint (`POST {EAP_API_INTERNAL_URL}/api/v1/mcp`) over HTTP, as the
Architect's run, and the handler code exists once. Each call presents a run token (`eap_run_store.run_tokens`):
signed with a key derived from `EAP_SECRETS_KEY`, naming the tenant and the run, valid for two minutes and minted per
call, so no long-lived key exists anywhere. The API accepts it only while the run is a live run of the built-in Architect
and records the Architect run as the actor of every call (`architect-run:<run id>` in the audit record and as the
`created_by` of what it writes). Tools tagged `human_only` there (`approvals.decide`, `agent.chat`) are refused for
this principal and hidden here.

The catalog is the control plane's own registry: `tools/list` of that endpoint (name, description, the `manage`
tag, the input schema from the tool's signature). Nothing here lists a tool by hand. The list is the one the control
plane answers this run: a run whose key may not change things is listed no `manage` tool it could not call (a connected
chat product's: only `workflow.run.start` and `workflow.schedule.set`), so it is kept per run.

Model-facing names: `eval.suite.create` is `control__eval_suite_create` (`eap_schemas.architect.control_tool_name`).
The model never sees the dotted names except in `platform__list_capabilities`; a call maps back through the
catalog, so the mapping round-trips even for names with underscores.

Gating: a `read` tool runs at once. A `manage` tool is declared `kind="unapproved"`, so the run defers it to
the approval card exactly like `architect__publish_workflow`, and only an approved call is sent. The card
summary comes from `control_approval_summary` (the tool's description and the arguments in plain words).
An approved manage call goes through the side-effect store (key `control:<run>:<tool call>`): a crashed and
replayed call returns its recorded result, and an unknown outcome is raised, never guessed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import anyio
from pydantic import TypeAdapter, ValidationError
from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import AbstractToolset
from pydantic_ai.toolsets.abstract import ToolsetTool
from pydantic_core import SchemaValidator, core_schema
from sqlalchemy.engine import Engine

from eap_observability import log_failure
from eap_observability.redaction import redact
from eap_run_store import ScheduleStore, platform_reads
from eap_run_store.definitions import CHANGED_SINCE_APPROVAL
from eap_run_store.run_tokens import mint_run_token, signing_key
from eap_runtime import RunDeps, SideEffectOutcomeUnknown, run_side_effect
from eap_schemas.secrets import SecretArguments
from eap_secrets.redaction import mask_stored_value
from eap_worker.card_binding import APPROVED_DRAFT_ARGUMENT, CONTROL_PUBLISH_TOOLS, UNBOUND_CARD_MESSAGE, approved_binding
from eap_worker.guarded_call import agent_call_key
from eap_schemas.architect import CONTROL_TOOL_PREFIX, control_tool_name
from eap_worker.read_only import is_read_only, refusal

log = logging.getLogger("eap_worker.control_bridge")

API_URL_ENV = "EAP_API_INTERNAL_URL"
MCP_PATH = "/api/v1/mcp"
LIST_TIMEOUT_S = 30.0
CALL_TIMEOUT_S = 330.0  # workflow.run.wait waits up to 300 s inside the handler
CATALOG_TTL_S = 60.0
CATALOG_CACHE_MAX = 256
MAX_RESULT_BYTES = 32 * 1024
READ, MANAGE = "read", "manage"
# A call of these that got no answer may have run, and repeating it starts another run: its outcome is unknown. Every
# other `manage` tool sets a state again, or makes a record that is refused by name or runs nothing by itself (each call
# also has its own approval card), so it keeps an ordinary result.
STARTS_A_RUN = frozenset({"workflow.run.start", "eval.run.start"})

_ANY_ARGS = SchemaValidator(core_schema.dict_schema(core_schema.str_schema(), core_schema.any_schema()))


@dataclass(frozen=True)
class ControlTool:
    """One control-plane tool as the API's registry describes it."""

    name: str  # `eval.suite.create`
    description: str
    kind: str  # read | manage
    input_schema: dict[str, Any]
    # The control plane takes `approved_draft_hash` (a publish held to the draft its card showed). An older one does not
    # know it, and a publish through it could not be held to the card.
    binds_draft: bool = False

    @property
    def tool_name(self) -> str:
        return control_tool_name(self.name)

    @property
    def gated(self) -> bool:
        return self.kind == MANAGE


def error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


# ------------------------------------------------------------------------------------ approval summary

_PAREN = re.compile(r"\s*\([^()]*\)")


def _title(description: str) -> str:
    """The first sentence of a control tool's description, without parentheticals, at most 140 characters."""
    flat = " ".join(description.split())
    sentence = re.split(r"(?<=[.;:])\s", _PAREN.sub("", flat), maxsplit=1)[0].rstrip(".;: ")
    if len(sentence) > 140:
        sentence = sentence[:140].rsplit(" ", 1)[0].rstrip(",;: ") + "…"
    return sentence or "Run a platform action"


def _phrase(key: str, value: Any) -> str:
    if isinstance(value, str):
        text = " ".join(value.split())
        shown = repr(text[:60] + "…") if len(text) > 60 else repr(text)
        return f"{key} {shown}"
    if isinstance(value, (list, tuple)):
        return f"{len(value)} {key}" if len(value) != 1 else f"1 item in {key}"
    if isinstance(value, dict):
        return f"{key} with {len(value)} field{'s' if len(value) != 1 else ''}"
    return f"{key} {value!r}" if value is not None else ""


# TODO(summary-dedup): this overlaps architect_tools.approval_summary_text for the eval tools; fold them into one follow-up.
def control_approval_summary(name: str, description: str | None, args: dict[str, Any]) -> str:
    """The approval card's one-paragraph summary of a gated control call, in the person's words: what the tool
    does (its description's first sentence) and the arguments it was called with (strings quoted, lists
    counted). Pure and deterministic; the same conventions as `architect_tools.approval_summary_text`
    (a sentence, then the specifics, ending with a full stop). `name` is the control name (`eval.suite.create`)
    and is only used when the description is not known."""
    title = _title(description) if description else name.replace(".", " ").replace("_", " ").capitalize()
    parts = [p for k, v in (args or {}).items() if (p := _phrase(str(k), v))]
    return f"{title}." + (f" With {', '.join(parts)}." if parts else "")


def control_summary_for_call(tool_name: str, args: dict[str, Any]) -> str:
    """The card summary for a model-facing `control__*` call: the description from the catalog this process
    listed for a run (a cold process after a restart has none and words it from the tool's name)."""
    for _listed_at, tools in list(_catalog_cache.values()):
        for tool in tools:
            if tool.tool_name == tool_name:
                return control_approval_summary(tool.name, tool.description, args)
    return control_approval_summary(tool_name[len(CONTROL_TOOL_PREFIX):], None, args)


RUN_START_TOOL_NAME = control_tool_name("workflow.run.start")
MAX_SUMMARY_INPUT_CHARS = 600


def run_start_summary(engine: Engine, tenant_id: str, args: dict[str, Any]) -> str | None:
    """The card of a gated workflow run start in the person's words: the workflow's name, the version and the
    input (bounded). It reads the name for this tenant (blocking: call it in the approval's begin step); None
    when the call names no workflow of the tenant, so the generic summary stands."""
    try:
        workflow_id = str(uuid.UUID(str(args.get("workflow_id"))))
    except ValueError:
        return None
    found = platform_reads.get_workflow(engine, tenant_id, workflow_id)
    if found is None:
        return None
    latest, asked = found["published_version"], args.get("version")
    if asked is None:
        version = f"the latest published version (now {latest})" if latest is not None else "no published version"
    elif asked == latest:
        version = f"version {asked}"
    else:
        version = f"version {asked} (the latest is {latest})"
    given = args.get("input")
    shown = json.dumps(given, ensure_ascii=False) if given else "none"
    if len(shown) > MAX_SUMMARY_INPUT_CHARS:
        shown = shown[:MAX_SUMMARY_INPUT_CHARS] + "…"
    return f"Start a run of workflow '{found['name']}', {version}. Input: {shown}."


SCHEDULE_SET_TOOL_NAME = control_tool_name("workflow.schedule.set")
# What would end a code span, start a new line or reorder the text (json.dumps itself escapes the C0 controls).
_UNSHOWABLE = re.compile("[`\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def _span(text: str) -> str:
    """`text` (already on one line) as a code span it cannot break out of, cut at the summary's bound."""
    text = _UNSHOWABLE.sub(lambda m: f"\\u{ord(m[0]):04x}", text)
    if len(text) <= MAX_SUMMARY_INPUT_CHARS:
        return f"`{text}`"
    return f"`{text[:MAX_SUMMARY_INPUT_CHARS]}` (cut; {len(text)} characters in all)"


def _word(value: Any) -> str:
    return _span(json.dumps(str(value), ensure_ascii=False)[1:-1])


def _masked(value: Any) -> Any:
    """What a schedule read shows of `value` (the API's `mask_value`, which the worker cannot import)."""
    if isinstance(value, str):
        return redact(value, max_length=sys.maxsize)
    if isinstance(value, dict):
        return {k: _masked(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked(v) for v in value]
    return value


def _input(value: Any) -> str:
    """A schedule's input, masked, as compact JSON: `{}` and `{"dry": true}` decide between a test and a live run."""
    return _span(json.dumps(_masked(mask_stored_value(value)), ensure_ascii=False, separators=(",", ":")))


def schedule_set_summary(engine: Engine, tenant_id: str, args: dict[str, Any]) -> str | None:
    """The card of a gated `workflow.schedule.set` in the person's words: the workflow, the schedule and what the call
    sets (old -> new for a change). A chat product's card is this text alone. It reads this tenant's rows (blocking:
    call it in the approval's begin step); None when the ids match no schedule of that workflow, or the call is one the
    tool refuses as it stands, so the generic summary stands."""
    try:
        workflow_id = str(uuid.UUID(str(args.get("workflow_id"))))
        asked = args.get("schedule_id")
        schedule_id = None if asked is None else str(uuid.UUID(str(asked)))
        # Read as the tool reads it: "false" is false.
        active = TypeAdapter(bool | None).validate_python(args.get("active"))
    except (ValueError, ValidationError):
        return None
    workflow = platform_reads.get_workflow(engine, tenant_id, workflow_id)
    if workflow is None:
        return None
    of = f"of workflow {_word(workflow['name'])}"
    shown = {"cron": _word, "timezone": _word, "input": _input, "name": _word}
    if schedule_id is None:
        name, cron = args.get("name"), args.get("cron")
        if name is None or cron is None:
            return None
        zone, value = args.get("timezone"), args.get("input")
        return (f"Create schedule {_word(name)} {of}: cron {_word(cron)}, "
                f"timezone {_word('UTC' if zone is None else zone)}, input {_input({} if value is None else value)}. "
                "It is active and starts runs by itself.")
    found = ScheduleStore(engine).get(tenant_id, schedule_id)
    if found is None or found["workflow_id"] != workflow_id:
        return None
    changes = [f"{key} {show(found[key])} -> {show(args[key])}"
               for key, show in shown.items() if args.get(key) is not None]
    if active is not None:
        changes.append(f"active {_span(json.dumps(found['active']))} -> {_span(json.dumps(active))}")
    after = ("active afterwards and starts runs by itself" if (found["active"] if active is None else active)
             else "paused afterwards and starts no runs until it is resumed")
    return (f"Change schedule {_word(found['name'])} {of}: {'; '.join(changes) or 'no field changes'}. It is {after}.")


# ------------------------------------------------------------------------------------------- the client


def api_url() -> str | None:
    value = os.environ.get(API_URL_ENV, "").strip()
    return value.rstrip("/") + MCP_PATH if value else None


def _token(tenant_id: str, run_id: str) -> str | None:
    secret = os.environ.get("EAP_SECRETS_KEY")
    return mint_run_token(signing_key(secret), tenant_id, run_id) if secret else None


def _default_client(url: str, token: str, timeout: float) -> Any:
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    return Client(StreamableHttpTransport(url, headers={"Authorization": f"Bearer {token}"}), timeout=timeout,
                  init_timeout=timeout)


# `(url, token, timeout) -> a FastMCP client`; replaced in tests to reach an in-process server.
_client_factory: Callable[[str, str, float], Any] = _default_client
_catalog_cache: dict[tuple[str, str], tuple[float, list[ControlTool]]] = {}  # (tenant, run) -> (listed at, tools)


def reset_cache() -> None:
    _catalog_cache.clear()


def _cache(tenant_id: str, run_id: str, tools: list[ControlTool]) -> None:
    now = time.monotonic()
    if len(_catalog_cache) >= CATALOG_CACHE_MAX:
        for key, (listed_at, _tools) in list(_catalog_cache.items()):
            if now - listed_at >= CATALOG_TTL_S:
                _catalog_cache.pop(key, None)
        if len(_catalog_cache) >= CATALOG_CACHE_MAX:
            _catalog_cache.clear()
    _catalog_cache[(tenant_id, run_id)] = (now, tools)


def _tags(tool: Any) -> set[str]:
    meta = getattr(tool, "meta", None) or {}
    return set(((meta.get("fastmcp") or {}).get("tags")) or ())


# Control tools the Architect has its own form of: the raw capability listing is far over MAX_RESULT_BYTES, and
# `architect.list_capabilities` pages it; the MCP server tools are the `architect.*_mcp_*` ones
# (eap_worker.architect_mcp), whose approval cards say what is installed or connected.
REPLACED_TOOLS = frozenset({
    "capability.list", "mcp.catalog.search", "mcp.server.list", "mcp.server.install", "mcp.server.runtime",
})


def _from_listed(tool: Any) -> ControlTool | None:
    tags = _tags(tool)
    if tool.name in REPLACED_TOOLS or "human_only" in tags or "internal" in tags:  # `internal`: the platform's own calls (provenance.record)
        return None
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {}
    return ControlTool(
        name=tool.name,
        description=(tool.description or "").strip(),
        kind=MANAGE if "manage" in tags else READ,
        input_schema=_model_facing(tool.name, schema) if isinstance(schema, dict) and schema else {"type": "object", "properties": {}},
        binds_draft=isinstance(schema, dict) and APPROVED_DRAFT_ARGUMENT in (schema.get("properties") or {}),
    )


# Arguments of one tool the model is not offered. `run_id` of a start is a retry key for outside callers: the bridge
# sends one approved call once (the side-effect ledger), and a model that invents one that is no UUID would fail the call
# after its card was approved.
_HIDDEN_ARGUMENTS: dict[str, tuple[str, ...]] = {"workflow.run.start": ("run_id",)}


def _hidden(name: str) -> tuple[str, ...]:
    """What the model never passes to the control tool `name`: what the platform sets itself (the hash of the draft a
    publish card showed) and `_HIDDEN_ARGUMENTS`."""
    return (APPROVED_DRAFT_ARGUMENT, *_HIDDEN_ARGUMENTS.get(name, ()))


def _model_facing(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """The tool's input schema without the arguments the model never passes (`_hidden`)."""
    hidden = _hidden(name)
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not set(hidden) & set(properties):
        return schema
    return {
        **schema,
        "properties": {k: v for k, v in properties.items() if k not in hidden},
        "required": [r for r in schema.get("required", []) if r not in hidden],
    }


async def fetch_catalog(tenant_id: str, run_id: str, *, refresh: bool = False) -> list[ControlTool] | dict[str, Any]:
    """The control plane's tools this Architect run may call (sorted by name), or an `{"error": ...}` dict."""
    cached = _catalog_cache.get((tenant_id, run_id))
    if not refresh and cached is not None and time.monotonic() - cached[0] < CATALOG_TTL_S:
        return cached[1]
    url, token = api_url(), _token(tenant_id, run_id)
    if url is None or token is None:
        return error("control_unavailable", f"the control plane is not configured for this worker ({API_URL_ENV} and EAP_SECRETS_KEY)")
    from fastmcp.telemetry import suppress_fastmcp_telemetry

    try:
        with suppress_fastmcp_telemetry(), anyio.fail_after(LIST_TIMEOUT_S):
            async with _client_factory(url, token, LIST_TIMEOUT_S) as client:
                listed = await client.list_tools()
    except Exception as exc:  # noqa: BLE001 - reduced to a stable code
        log_failure(log, "control catalog unavailable", exc, code="control_unavailable", run_id=run_id, tenant_id=tenant_id)
        return error("control_unavailable", "the platform control plane could not be reached; try again shortly")
    tools = sorted((t for t in map(_from_listed, listed) if t is not None), key=lambda t: t.name)
    _cache(tenant_id, run_id, tools)
    return tools


def _text_of(result: Any) -> Any:
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text:
            try:
                return json.loads(text)
            except ValueError:
                return text
    return None


def _bound(data: Any, max_bytes: int = MAX_RESULT_BYTES) -> Any:
    text = json.dumps(data, default=str)
    if len(text.encode("utf-8")) <= max_bytes:
        return data
    return {"truncated": True, "bytes": len(text.encode("utf-8")), "preview": text[:2000]}


async def call_control(
    tenant_id: str, run_id: str, name: str, args: dict[str, Any], *, max_bytes: int = MAX_RESULT_BYTES,
    unknown_key: str | None = None,
) -> dict[str, Any]:
    """One control tool call as the Architect's run: the tool's structured result, or `{"error": {code, message}}`
    (a refusal of the control plane keeps its own code and message). A result over `max_bytes` is replaced by a
    `truncated` preview: the default is what a model may be handed; a caller that parses the answer itself passes
    the size it can take. `unknown_key` (the side-effect key of a call that must not be repeated): an answer lost after
    the request may have been sent raises SideEffectOutcomeUnknown instead."""
    url, token = api_url(), _token(tenant_id, run_id)
    if url is None or token is None:
        return error("control_unavailable", f"the control plane is not configured for this worker ({API_URL_ENV} and EAP_SECRETS_KEY)")
    from fastmcp.telemetry import suppress_fastmcp_telemetry

    sent, result = False, None
    try:
        with suppress_fastmcp_telemetry(), anyio.fail_after(CALL_TIMEOUT_S):
            async with _client_factory(url, token, CALL_TIMEOUT_S) as client:
                sent = True
                result = await client.call_tool(name, args, raise_on_error=False)
    except Exception as exc:  # noqa: BLE001
        log_failure(log, "control call failed", exc, code="control_unavailable", run_id=run_id, tenant_id=tenant_id, tool=name)
        if result is None:  # else the answer arrived and only closing the session failed: keep it
            if not sent:
                return error("control_unavailable", "the platform control plane could not be reached; the call was not sent")
            if unknown_key is not None:
                raise SideEffectOutcomeUnknown(unknown_key) from None
            return error("control_unavailable", "the platform control plane did not answer; the call may or may not have run")
    data = getattr(result, "structured_content", None)
    if data is None:
        data = _text_of(result)
    if getattr(result, "is_error", False):
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            return {"error": {"code": str(data["error"].get("code", "error")), "message": str(data["error"].get("message", ""))[:500]}}
        return error("control_error", str(data)[:500] if data else "the call was refused")
    return _bound(data if isinstance(data, dict) else {"result": data}, max_bytes)


# ---------------------------------------------------------------------------------------------- tools


def _ids(ctx: RunContext[RunDeps]) -> tuple[str, str]:
    return ctx.deps.tenant_id, str(ctx.deps.run_id)


def _offered(ctx: RunContext[RunDeps], tools: list[ControlTool]) -> list[ControlTool]:
    """The catalog this run may use: for a read-only person, the `read` tools (eap_worker.read_only)."""
    return [t for t in tools if t.kind == READ] if is_read_only(ctx.deps) else tools


def capability_entry(tool: ControlTool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "tool": tool.tool_name,
        "description": " ".join(tool.description.split()),
        "kind": tool.kind,
        "requires_approval": tool.gated,
    }


def list_capabilities_result(tools: list[ControlTool], query: str | None = None) -> dict[str, Any]:
    q = (query or "").strip().lower()
    chosen = [t for t in tools if not q or q in t.name.lower() or q in t.description.lower()]
    return {
        "total": len(tools),
        "matched": len(chosen),
        "capabilities": [capability_entry(t) for t in chosen],
        "how_to_call": "Call a capability as its `tool` name. Tools with requires_approval ask the person first.",
    }


async def list_capabilities(ctx: RunContext[RunDeps], query: str | None = None) -> dict[str, Any]:
    """List what the platform's control plane can do, beyond your other tools: each capability's name, tool name
    (call it as that tool), one-line description, kind (read or manage) and whether a call asks the person for
    approval. `query` keeps the ones whose name or description contains that text (for example "eval", "schedule",
    "knowledge"). Call this first when a request is not covered by your other tools."""
    tenant_id, run_id = _ids(ctx)
    tools = await fetch_catalog(tenant_id, run_id)
    if isinstance(tools, dict):
        return tools
    return list_capabilities_result(_offered(ctx, tools), query)


class ControlToolset(AbstractToolset[Any]):
    """The `control__*` tools of the built-in Architect's run. The definitions come from the API's registry inside
    the `get_tools` step (recorded, so a replay does not list again); a call rebuilds from the recorded
    definition."""

    @property
    def id(self) -> str | None:
        return None  # always inside the run's DynamicToolset, which carries the durable id

    @property
    def names(self) -> frozenset[str]:
        return frozenset()

    def owns(self, name: str) -> bool:
        return name.startswith(CONTROL_TOOL_PREFIX)

    def _tool(self, tool_def: ToolDefinition) -> ToolsetTool[Any]:
        return ToolsetTool(toolset=self, tool_def=tool_def, max_retries=1, args_validator=_ANY_ARGS)

    async def get_tools(self, ctx: RunContext[Any]) -> dict[str, ToolsetTool[Any]]:
        tenant_id, run_id = _ids(ctx)
        catalog = await fetch_catalog(tenant_id, run_id)
        if isinstance(catalog, dict):  # not configured or unreachable: the Architect runs without the bridge
            log.warning("control bridge off for run %s: %s", run_id, catalog["error"]["code"])
            return {}
        out: dict[str, ToolsetTool[Any]] = {}
        for tool in _offered(ctx, catalog):
            note = " A person approves each call." if tool.gated else ""
            out[tool.tool_name] = self._tool(ToolDefinition(
                name=tool.tool_name,
                description=tool.description + note,
                parameters_json_schema=tool.input_schema,
                kind="unapproved" if tool.gated else "function",
                metadata={"control": tool.name, "control_kind": tool.kind, "binds_draft": tool.binds_draft},
            ))
        return out

    async def get_tool_for_tool_def(self, tool_def: ToolDefinition, ctx: RunContext[Any]) -> ToolsetTool[Any]:
        if not self.owns(tool_def.name):
            raise KeyError(tool_def.name)
        return self._tool(tool_def)

    async def call_tool(self, name: str, tool_args: dict[str, Any], ctx: RunContext[Any], tool: ToolsetTool[Any]) -> Any:
        meta = tool.tool_def.metadata or {}
        control_name = meta.get("control")
        if not isinstance(control_name, str):
            return error("unknown_tool", f"{name} is not a control tool")
        tenant_id, run_id = _ids(ctx)
        if meta.get("control_kind") != READ and is_read_only(ctx.deps):
            return refusal()
        if meta.get("control_kind") != MANAGE:
            return await call_control(tenant_id, run_id, control_name, tool_args)
        if ctx.tool_call_id is None:
            raise ValueError("tool_call_id is required for a gated control call")
        key = agent_call_key(ctx, f"control:{run_id}:{ctx.tool_call_id}", "control")
        loop = asyncio.get_running_loop()
        sent = {k: v for k, v in tool_args.items() if k not in _hidden(control_name)}  # not the model's to set
        if name in CONTROL_PUBLISH_TOOLS:
            # A publish publishes the draft its card showed (eap_worker.card_binding); the control plane compares.
            from eap_worker.runtime import get_runtime

            if meta.get("binds_draft") is not True:
                return error("control_unavailable", "the control plane cannot hold a publish to the draft its card showed yet; nothing was published, try again shortly")
            bound = await asyncio.to_thread(approved_binding, get_runtime().event_log, tenant_id, run_id, ctx.tool_call_id)
            shown = None if bound is None else bound.get(_definition_id(sent.get(CONTROL_PUBLISH_TOOLS[name][1])) or "")
            if shown is None:
                return error(CHANGED_SINCE_APPROVAL, UNBOUND_CARD_MESSAGE)
            sent[APPROVED_DRAFT_ARGUMENT] = shown

        unknown_key = key if control_name in STARTS_A_RUN else None

        def call() -> dict[str, Any]:
            return asyncio.run_coroutine_threadsafe(
                call_control(tenant_id, run_id, control_name, sent, unknown_key=unknown_key), loop).result()

        result, _performed = await asyncio.to_thread(run_side_effect, ctx.deps.side_effects, key, call)
        return result


def _definition_id(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def control_toolset_for_run(spec: Any) -> ControlToolset | None:
    """The bridge for a run whose spec lists `platform.list_capabilities` (only the built-in Architect may: the
    `platform.` prefix is built-in only), else None, so every other run's toolset is unchanged."""
    from eap_schemas.architect import CONTROL_LIST_TOOL_ID

    return ControlToolset() if CONTROL_LIST_TOOL_ID in spec.tools else None


def register_control_tools(registry: Any) -> None:
    registry.register("platform.list_capabilities", list_capabilities, description=(list_capabilities.__doc__ or "").strip(),
                      side_effect=False, secret_args=SecretArguments(only=()))


__all__ = [
    "ControlTool", "ControlToolset", "call_control", "control_approval_summary", "control_toolset_for_run",
    "fetch_catalog", "list_capabilities_result", "register_control_tools", "reset_cache",
]
