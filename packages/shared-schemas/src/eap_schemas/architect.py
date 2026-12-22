"""The Architect's restricted definition formats and the functions that compile them (Task 3).

The Architect (a built-in agent) and the Architect page describe agents and workflows in two small,
strict formats. Everything outside them takes the platform default. Each format is compiled by one
pure, deterministic function into the full `AgentSpec` or `WorkflowSpec`, which is then validated
by the ordinary validators; the compile step refuses anything the tenant's `Allowlist` did not offer.

Ids here are slugs (`^[a-z][a-z0-9-]{1,47}$`), never row ids: a slug is what the model and the page
see; the worker resolves it to the row. The Allowlist's `agents` entries carry the row id only in a
field that is excluded from every dump, so it can reach `compile_workflow` but never the model.

No I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping

import hashlib
import re
from typing import Annotated, Any, Literal, Union, get_args
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)

from eap_schemas import AgentSpec, ApprovalPolicy, KnowledgeBaseRef, McpToolRef, MemoryConfig, ModelRef, ModelSettings
from eap_schemas.bot import BotSpec
from eap_schemas.output import OutputMode, OutputSpec
from eap_schemas.permissions import MAX_AGENT_CONNECTIONS, ConnectionName
from eap_schemas.secrets import MAX_AGENT_SECRETS, SecretName
from eap_schemas.supervision import SupervisionSpec
from eap_schemas.tools import (
    ARCHITECT_GATED_TOOL_IDS,
    SUGGEST_REPLIES_TOOL_ID,
    TOOL_DECLARATIONS,
    ToolCategory,
    ToolUsableIn,
    tool_summary,
    ungated_always_gated_tools,
)
from eap_schemas.agent_tools import AGENT_TOOL_NAME_PATTERN
from eap_schemas.workflow_tools import (
    MAX_WORKFLOW_DESCRIPTION_CHARS,
    MAX_WORKFLOW_TOOLS_PER_AGENT,
    WorkflowToolRef,
)
from eap_schemas.workflows import (
    MAX_FOREACH_CONCURRENCY,
    MAX_LOOP_ITERATIONS,
    MAX_STEPS,
    TODO_TOOL_ID,
    AgentStep,
    ApprovalStep,
    BranchStep,
    ForeachStep,
    InputStep,
    LoopStep,
    McpToolStep,
    McpToolStep,
    ParallelStep,
    SleepStep,
    SubWorkflowStep,
    ToolStep,
    WorkflowSpec,
)

AGENT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,47}$")
STEP_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
RESERVED_STEP_IDS = frozenset({"run_end"})
# Slugs the Architect may never create or edit: the built-in specs.
RESERVED_AGENT_IDS = frozenset({"architect", "architect-drafter", "architect-workflow-drafter", "scorer-suggester"})
# The code denylist. A tool whose id starts with one of these is never offered to a created agent or
# a created workflow, whatever the tool registry holds: the Architect's own tools, the platform
# tools of the knowledge and memory features (they come with the spec's own fields), and anything
# that touches files, shells, processes or the host.
ARCHITECT_DENIED_TOOL_PREFIXES: tuple[str, ...] = (
    "architect.",
    "knowledge.",
    "kb.",
    "settings.",
    "workflow.",
    "workflows.",  # the workflow management capability: a person grants it, never a created definition
    "operations.",  # the operations capability (proposing platform changes as cards): the same, a person grants it
    "webhook.",
    "knowledge_search",
    "memory.",  # shared memory is attached to an agent by a person (memory.shared), never offered as a tool
    "retrieve",
    "update_working_memory",
    "final_result",
    "file.",
    "files.",
    "fs.",
    "shell.",
    "bash.",
    "exec.",
    "process.",
    "host.",
    "sandbox.",
    "platform.",
    "admin.",
    "import.",  # the `todo` step's placeholder: only compile_workflow writes it, from a todo step
)
# Registry tools offered to created agents but always behind a person's approval, besides every tool
# the registry marks as having a side effect and every MCP tool.
GATED_TOOL_IDS: frozenset[str] = frozenset({"tickets.create"})

# The Architect's tools that change what is live or what runs by itself (Task 4). A built-in agent that
# lists one must list it in `approvals.tools` too: the API refuses the spec (422 approval_required) and
# the worker refuses the run, so no path reaches them without a person's recorded approval.

# The knowledge base the Architect's design-knowledge search reads: one per tenant, found by this name.
DESIGN_KB_NAME = "Durable platform docs"
SEARCH_DESIGN_KNOWLEDGE_TOOL_ID = "architect.search_design_knowledge"

# Every tool of the Architect agent (Tasks 3 and 4): the read tools, the two draft tools, then the gated
# ones. The seed lists all of them in the Architect's `tools`; the worker registers exactly these ids.
ARCHITECT_TOOL_IDS: tuple[str, ...] = (
    "architect.list_approved_tools",
    "architect.list_created_agents",
    "architect.list_agent_versions",
    "architect.list_created_workflows",
    "architect.list_workflow_versions",
    "architect.list_workflow_step_kinds",
    "architect.list_capabilities",
    "architect.get_capability",
    SEARCH_DESIGN_KNOWLEDGE_TOOL_ID,
    "architect.save_agent",
    "architect.save_workflow",
    "architect.list_eval_suites",
    "architect.get_eval_run",
    "architect.list_mcp_catalog",
    "architect.list_mcp_servers",
    *ARCHITECT_GATED_TOOL_IDS,
)

# The Architect's read-only view of the tenant (not gated: nothing here writes). Like `architect.*` they belong
# to the built-in Architect only; `platform.` is also in ARCHITECT_DENIED_TOOL_PREFIXES, so a created agent is
# never offered one.
ARCHITECT_PLATFORM_TOOL_IDS: tuple[str, ...] = (
    "platform.list_knowledge_bases",
    "platform.get_knowledge_base",
    "platform.list_source_syncs",
    "platform.list_workflows",
    "platform.get_workflow",
    "platform.list_agents",
    "platform.list_schedules",
    "platform.list_recent_runs",
    "platform.get_run",
    "platform.list_runs",
    "platform.list_capabilities",
)
# What an Architect turn for a read-only person (a tenant viewer) may be offered: the tools that change nothing. An
# allowlist, so a new tool is withheld until it is listed here. (`platform.list_capabilities` brings the control bridge,
# which then offers `read` control tools only.)
ARCHITECT_READ_TOOL_IDS: tuple[str, ...] = (
    *(t for t in ARCHITECT_TOOL_IDS if t.startswith(("architect.list_", "architect.get_"))),
    SEARCH_DESIGN_KNOWLEDGE_TOOL_ID,  # reads the tenant's documentation knowledge base
    *ARCHITECT_PLATFORM_TOOL_IDS,
    SUGGEST_REPLIES_TOOL_ID,  # buttons under an answer: changes nothing
)
# The Architect's bridge to the MCP control plane: every control tool `a.b.c` is callable as
# `control__a_b_c` (a run's tool names are discovered at run time with `platform.list_capabilities`, never
# listed in the spec). The bridge belongs to the built-in Architect only.
CONTROL_TOOL_PREFIX = "control__"
CONTROL_LIST_TOOL_ID = "platform.list_capabilities"
# What a run that another part of the platform starts to finish one workflow is offered: the read tools without the
# control bridge (such a run has no chat, so no suggested replies either), and draft saves only. Nothing publishes.
# They are not offered the design knowledge search: they finish one given workflow and carry no system context.
# An import's open items (eap_schemas.import_resolution): the one workflow draft. Third-party text travels in that run, so
# it writes no agent.
ARCHITECT_IMPORT_TOOL_IDS: frozenset[str] = frozenset(
    (set(ARCHITECT_READ_TOOL_IDS) - {CONTROL_LIST_TOOL_ID, SUGGEST_REPLIES_TOOL_ID, SEARCH_DESIGN_KNOWLEDGE_TOOL_ID})
    | {"architect.save_workflow"})
# A Bot's hand-off (eap_worker.workflow_management): also agent drafts, since a fix may need a new agent. Which agents it
# may write is decided per hand-off (the worker's `handoff_scope`).
ARCHITECT_HANDOFF_TOOL_IDS: frozenset[str] = ARCHITECT_IMPORT_TOOL_IDS | {"architect.save_agent"}


def control_tool_name(control_name: str) -> str:
    """The Architect's tool name for a control-plane tool: `eval.suite.create` -> `control__eval_suite_create`."""
    return CONTROL_TOOL_PREFIX + control_name.replace(".", "_")
# Tool-id prefixes only a built-in agent row may list (the API refuses the spec, the worker the run).
BUILTIN_ONLY_TOOL_PREFIXES: tuple[str, ...] = ("architect.", "platform.")


def ungated_architect_tools(tools: Iterable[str], approval_tools: Iterable[str] | None) -> list[str]:
    """The gated Architect tools in `tools` that `approval_tools` (spec.approvals.tools) does not list."""
    return [t for t in ungated_always_gated_tools(tools, approval_tools) if t in ARCHITECT_GATED_TOOL_IDS]


MAX_AGENT_TOOLS = 32
END = "end"  # a step's `next` that ends the workflow
RETURN_TOOL_ID = "workflow.return"
MAX_BRANCHES = 4
_PLACEHOLDER = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")
_VALID_PLACEHOLDER = re.compile(r"^(?:input|previous|steps\.[a-z][a-z0-9_]{0,63})$")


# Ids a model invents when it has nothing to say; a spec that carries one gets an id from its name.
GENERIC_IDS = ("definition", "id", "agent", "workflow", "<id>", "spec", "draft", "new", "untitled", "test")


def slugify(name: str, kind: Literal["agent", "workflow"] = "agent") -> str:
    """A slug (`AGENT_ID_PATTERN`) from a name: lowercase words joined by dashes, at most 48 characters.
    A name with no Latin letters or digits (CJK, say) gets `<kind>-` and four hex digits of its hash, so
    the same name always maps to the same id. (No transliteration library is a dependency, so CJK is not romanised.)"""
    fallback = f"{kind}-{hashlib.sha1(name.strip().encode(), usedforsecurity=False).hexdigest()[:4]}"
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48].strip("-")
    if not slug:
        return fallback
    if not slug[0].isalpha():
        slug = f"a-{slug}".strip("-")[:48].strip("-")
    return slug if AGENT_ID_PATTERN.fullmatch(slug) else fallback


def is_generic_id(value: str | None) -> bool:
    """True when `value` is missing or one of `GENERIC_IDS`: the id should come from the name."""
    return value is None or value.strip().lower() in GENERIC_IDS


# Tools under a denied prefix that a created workflow's tool step may still use. `workflow.return` only shapes a
# result; `workflow.history` reads the calling workflow's own runs; `kb.originals.move` is published only by a
# tenant admin with `edit` on the knowledge base it names (eap_run_store.definitions).
WORKFLOW_STEP_TOOL_IDS: tuple[str, ...] = ("workflow.return", "workflow.history", "kb.originals.move")
# What only a workflow tool step can use, as the declarations say: a created agent is never granted one.
WORKFLOW_ONLY_TOOL_IDS: tuple[str, ...] = tuple(i for i, d in TOOL_DECLARATIONS.items() if d.usable_in == "workflow")


def is_denied_tool(tool_id: str) -> bool:
    if tool_id in WORKFLOW_STEP_TOOL_IDS:
        return False
    return any(tool_id == p or tool_id.startswith(p) for p in ARCHITECT_DENIED_TOOL_PREFIXES)


APPROVAL_NOTE = (
    "Approvals gate agent-initiated calls only: an agent's call to this tool waits for a person; a workflow tool "
    "step runs as published, with no approval each run."
)


def offer_tool(
    tool_id: str, title: str, description: str, *, side_effect: bool = False, host_only: bool = False,
    input_schema: dict[str, Any] | None = None, example: dict[str, Any] | None = None,
    result_example: Any = None, result_schema: dict[str, Any] | None = None,
) -> "AllowlistTool | None":
    """The allowlist entry for one platform tool, or None when the code denylist or `host_only` keeps it
    from created agents. `requires_approval` is the tool's side effect or its place in GATED_TOOL_IDS.
    The one rule both the worker (its registry) and the API (the tool declarations) apply, so the two
    allowlists cannot drift apart."""
    if host_only or is_denied_tool(tool_id):
        return None
    declared = TOOL_DECLARATIONS.get(tool_id)
    return AllowlistTool(
        id=tool_id, title=title, description=description or title,
        summary=tool_summary(description or title, declared.summary if declared else None),
        category=(declared and declared.category) or "general",
        usable_in=(declared and declared.usable_in) or "both",
        integration=declared.integration if declared else None,
        requires_approval=bool(side_effect) or tool_id in GATED_TOOL_IDS,
        input_schema=input_schema, example=example, result_example=result_example, result_schema=result_schema,
    )


# ------------------------------------------------------------------------------------- allowlist


class AllowlistTool(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    title: str
    description: str
    # For pickers (the tool's declaration): one line, the group it is listed in, and whether an agent, a workflow
    # tool step or both may use it. This list holds both kinds; an agent is offered no `workflow` one.
    summary: str = ""
    category: ToolCategory = "general"
    usable_in: ToolUsableIn = "both"
    # For people only: the outside service the tool is for (ToolDeclaration.integration), None for a general tool.
    integration: str | None = None
    # Kept for the Studio: true when an agent that is granted the tool waits for a person on each call.
    requires_approval: bool = False
    # Where that applies: `agent_runs` an agent's own call waits for approval; `workflow_steps` is always false,
    # because a workflow tool step runs as published (the person reviewed the workflow when publishing it).
    approval: dict[str, bool] = Field(default_factory=dict)
    approval_note: str = ""
    # The tool's argument schema and one short example call (arguments), so a model can call it without guessing.
    input_schema: dict[str, Any] | None = None
    example: dict[str, Any] | None = None
    # What the tool returns (a step's output is exactly this value): an example and, where cheap, a JSON Schema.
    result_example: Any = None
    result_schema: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def _approval(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        agent_runs = bool(data.get("requires_approval", False))
        out = dict(data)
        out["approval"] = {"agent_runs": agent_runs, "workflow_steps": False}
        out["approval_note"] = APPROVAL_NOTE if agent_runs else ""
        return out


class AllowlistMcpServer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str  # the server name (what `McpToolRef.server` holds)
    name: str
    tools: tuple[str, ...] = ()


class AllowlistKnowledgeBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str


class AllowlistModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str  # "provider:name"
    provider: str
    capabilities: dict[str, Any] = Field(default_factory=dict)


class AllowlistAgent(BaseModel):
    """An Architect-made agent a created workflow may name (draft or published; publishing the workflow needs a published version)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str  # slug
    name: str
    # The row id, for compile_workflow only. Excluded from every dump: it never reaches the model.
    row_id: str | None = Field(default=None, exclude=True)


class AllowlistWorkflow(BaseModel):
    """A published workflow a `workflow` step may run and an agent may call as a tool (`workflow_tools`). `input_schema` is the published version's: it says what the
    step's params must be."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str  # slug, else the workflow's uuid
    name: str
    published_version: int
    input_schema: dict[str, Any] = Field(default_factory=dict)
    # The row id, for compile_workflow only. Excluded from every dump.
    row_id: str | None = Field(default=None, exclude=True)


class Allowlist(BaseModel):
    """What a created agent or workflow of this tenant may use. The single source for the read tool,
    the page's pickers and the compile functions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tools: tuple[AllowlistTool, ...] = ()
    mcp_servers: tuple[AllowlistMcpServer, ...] = ()
    knowledge_bases: tuple[AllowlistKnowledgeBase, ...] = ()
    models: tuple[AllowlistModel, ...] = ()
    agents: tuple[AllowlistAgent, ...] = ()
    workflows: tuple[AllowlistWorkflow, ...] = ()
    default_model: str | None = None


# --------------------------------------------------------------------------------- agent format


class ArchitectModelSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, gt=0, le=200_000)


class ArchitectMcpTool(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    server: str = Field(min_length=1, max_length=100)
    tool: str = Field(min_length=1, max_length=128)


class ArchitectWorkflowTool(BaseModel):
    """One workflow the agent may call as a tool; `workflow` is an id of the allowlist's workflows."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, pattern=AGENT_TOOL_NAME_PATTERN)
    description: str | None = Field(default=None, max_length=MAX_WORKFLOW_DESCRIPTION_CHARS)
    mode: Literal["wait", "background"] = "wait"  # background: for a long workflow; the agent gets only a run reference


def as_uuid(value: str | None) -> str | None:
    """The canonical (lowercase, hyphenated) form of `value` when it is a UUID, else None."""
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value.strip()))
    except ValueError:
        return None


def _check_id(value: str | None) -> str | None:
    """A definition's `id`: a slug, or the UUID of an existing definition (a save then updates that one). A
    placeholder (`definition`, `id`, `agent`, `workflow`, `<id>`, ...) is no id: the slug comes from the name."""
    if value is None or is_generic_id(value):
        return None
    return as_uuid(value) or _check_slug(value)


def _check_slug(value: str | None, what: str = "id") -> str | None:
    if value is not None and not AGENT_ID_PATTERN.fullmatch(value):
        raise ValueError(f"{what} must match ^[a-z][a-z0-9-]{{1,47}}$")
    return value


class ArchitectAgentSpec(BaseModel):
    """The agent format the Architect may write. Strict: unknown fields are refused."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=80)
    id: str | None = None
    description: str = Field(default="", max_length=300)
    instructions: str = Field(min_length=1, max_length=8000)
    model: str | None = Field(default=None, max_length=257)  # "provider:name"
    tools: tuple[str, ...] = Field(default=(), max_length=MAX_AGENT_TOOLS)
    mcp_tools: tuple[ArchitectMcpTool, ...] = Field(default=(), max_length=MAX_AGENT_TOOLS)
    knowledge_bases: tuple[str, ...] = Field(default=(), max_length=8)
    workflow_tools: tuple[ArchitectWorkflowTool, ...] = Field(default=(), max_length=MAX_WORKFLOW_TOOLS_PER_AGENT)
    memory: bool = False
    model_settings: ArchitectModelSettings | None = None
    # A JSON Schema object every answer must match (structured output). A workflow step then reads a field as
    # `steps.<id>.output.<field>`.
    output_schema: dict[str, Any] | None = None
    # How the model is made to give that object (`OutputSpec.mode`). null: a save keeps the draft's mode, and a new agent
    # takes the platform default and stores none. "tool" goes back to the default.
    output_mode: OutputMode | None = None
    # The Bot mark and the supervision settings (eap_schemas.bot, eap_schemas.supervision). null: a save keeps what the
    # draft has. A value replaces the whole section, so state every setting it should keep.
    bot: BotSpec | None = None
    supervision: SupervisionSpec | None = None
    # The names (no `secret:` prefix) of the stored secrets the agent passes to its tools; publishing grants them
    # (`AgentSpec.secrets`). null: a save keeps the draft's. A list replaces it, and [] clears it.
    secrets: tuple[SecretName, ...] | None = Field(default=None, max_length=MAX_AGENT_SECRETS)
    # The connections (by name) the agent may call through (`AgentSpec.connections`). Kept and replaced like `secrets`.
    connections: tuple[ConnectionName, ...] | None = Field(default=None, max_length=MAX_AGENT_CONNECTIONS)

    @field_validator("connections")
    @classmethod
    def _connections(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("connections must be unique")
        return value

    @field_validator("secrets")
    @classmethod
    def _secrets(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is not None and len(set(value)) != len(value):
            raise ValueError("secrets must be unique")
        return value

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name cannot be blank")
        return value.strip()

    @field_validator("id")
    @classmethod
    def _id(cls, value: str | None) -> str | None:
        return _check_id(value)

    @field_validator("model")
    @classmethod
    def _model(cls, value: str | None) -> str | None:
        if value is not None and (":" not in value or value.startswith(":") or value.endswith(":")):
            raise ValueError('model must look like "provider:name"')
        return value

    @model_validator(mode="after")
    def _output(self) -> ArchitectAgentSpec:
        if self.output_mode is not None and self.output_schema is None:
            raise ValueError("output_mode needs output_schema: give the schema as well")
        return self


def offered_workflows(allowlist: Allowlist) -> dict[str, AllowlistWorkflow]:
    """The offered workflows an agent's `workflow_tools` may name, keyed by their id and by their row id (what a stored
    agent spec carries, so a definition read back can be saved again)."""
    found = [w for w in allowlist.workflows if w.row_id]
    return {**{w.row_id: w for w in found}, **{w.id: w for w in found}}


# The AgentSpec sections every save writes from the restricted format: leaving an optional one out clears it. The
# format states only part of some (`_keep_draft` keeps the rest of them).
ARCHITECT_WRITTEN_SECTIONS: tuple[str, ...] = (
    "spec_version", "name", "instructions", "model", "tools", "mcp_tools", "knowledge_bases", "workflow_tools",
    "memory", "model_settings", "output", "approvals",
)
# Written only when the save states them. Every section in neither list is the draft's, a future one included.
ARCHITECT_STATED_SECTIONS: tuple[str, ...] = ("bot", "supervision", "secrets", "connections")


def compile_agent(spec: ArchitectAgentSpec, allowlist: Allowlist, draft: Mapping[str, Any] | None = None) -> AgentSpec:
    """The full `AgentSpec` a save of a restricted spec writes. `draft` is the stored draft it replaces (None: a new
    agent): what the format cannot state is kept from it. One rule:

    - a section in `ARCHITECT_WRITTEN_SECTIONS` is written from `spec`; the settings inside it that the format has no
      field for stay (a knowledge base's `top_k`, the memory configuration, `top_p`, a workflow tool's limits, the
      output's name, and its mode while `output_mode` is null);
    - `bot`, `supervision`, `secrets` and `connections` are written when `spec` states them, else kept;
    - every other section is kept;
    - a tool the Architect may not grant (`is_denied_tool`) that the draft already lists stays, and an approval a
      person set stays while its tool does.

    Raises ValueError("agent_invalid: ...") when what is kept and what is written do not make a valid spec together,
    and as `_compile_stated` does for what the allowlist did not offer."""
    if draft is None:
        return _compile_stated(spec, allowlist)
    kept_tools = [t for t in draft.get("tools") or () if is_denied_tool(t)]
    spec = spec.model_copy(update={"tools": tuple(t for t in spec.tools if t not in kept_tools)})
    merged = _keep_draft(spec, _compile_stated(spec, allowlist).model_dump(mode="json"), draft, kept_tools)
    try:
        return AgentSpec.model_validate(merged)
    except ValidationError as exc:
        raise _agent_invalid(exc) from None


def _keep_draft(
    spec: ArchitectAgentSpec, new: dict[str, Any], draft: Mapping[str, Any], kept_tools: list[str]
) -> dict[str, Any]:
    """The draft with the written sections of `new` over it (see `compile_agent`)."""
    written = {*ARCHITECT_WRITTEN_SECTIONS, *(n for n in ARCHITECT_STATED_SECTIONS if getattr(spec, n) is not None)}
    merged = {**{k: v for k, v in draft.items() if k not in written}, **new}

    tools = list(new["tools"])
    for position, tool_id in enumerate(draft.get("tools") or ()):
        if tool_id in kept_tools:
            tools.insert(min(position, len(tools)), tool_id)
    merged["tools"] = tools

    settings = draft.get("model_settings") or {}
    merged["model_settings"] = {
        **{k: v for k, v in settings.items() if k not in ArchitectModelSettings.model_fields}, **new["model_settings"],
    }
    if "memory" in new and draft.get("memory") is not None:
        merged["memory"] = draft["memory"]
    if "knowledge_bases" in new:  # the format names a knowledge base only: its retrieval settings are the draft's
        old = {ref["id"]: ref for ref in draft.get("knowledge_bases") or ()}
        merged["knowledge_bases"] = [old.get(ref["id"], ref) for ref in new["knowledge_bases"]]
    if "workflow_tools" in new:
        stated = {"workflow_id", *ArchitectWorkflowTool.model_fields}
        old = {ref["workflow_id"]: ref for ref in draft.get("workflow_tools") or ()}
        merged["workflow_tools"] = [
            {**{k: v for k, v in old.get(ref["workflow_id"], {}).items() if k not in stated}, **ref}
            for ref in new["workflow_tools"]
        ]
    if "output" in new and draft.get("output"):
        merged["output"] = {**draft["output"], **new["output"]}

    approvals = draft.get("approvals") or {}
    gateable = {*tools, *(f"{ref['server']}/{ref['tool']}" for ref in new.get("mcp_tools") or ())}
    gated = [entry for entry in approvals.get("tools") or () if entry in gateable]
    gated += [entry for entry in (new.get("approvals") or {}).get("tools") or () if entry not in gated]
    if gated:
        merged["approvals"] = {**approvals, "tools": gated}
    else:
        merged.pop("approvals", None)
    return merged


def _agent_invalid(exc: ValidationError) -> ValueError:
    problems = "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())
    return ValueError(f"agent_invalid: {problems}")


def _compile_stated(spec: ArchitectAgentSpec, allowlist: Allowlist) -> AgentSpec:
    """The full `AgentSpec` for what a restricted spec states. Raises ValueError("tool_not_allowed: <id>") for a
    tool (or MCP tool, as "server/tool") the allowlist did not offer or the code denylist forbids,
    and `model_not_allowed`, `model_required`, `knowledge_base_not_allowed` likewise.

    Approvals are not editable in the restricted format: `approvals.tools` lists every granted tool
    the allowlist marks `requires_approval` and every granted MCP tool."""
    offered = {t.id: t for t in allowlist.tools}
    for tool_id in spec.tools:
        if is_denied_tool(tool_id) or tool_id in WORKFLOW_ONLY_TOOL_IDS or tool_id not in offered:
            raise ValueError(f"tool_not_allowed: {tool_id}")
    servers = {s.id: s for s in allowlist.mcp_servers}
    for ref in spec.mcp_tools:
        server = servers.get(ref.server)
        if server is None or ref.tool not in server.tools:
            raise ValueError(f"tool_not_allowed: {ref.server}/{ref.tool}")
    kb_ids = {kb.id for kb in allowlist.knowledge_bases}
    for kb in spec.knowledge_bases:
        if kb not in kb_ids:
            raise ValueError(f"knowledge_base_not_allowed: {kb}")
    from eap_schemas.architect_seed import rank_model_ids  # lazy: architect_seed imports this module

    callable_ = offered_workflows(allowlist)
    for ref in spec.workflow_tools:
        if ref.workflow not in callable_:
            raise ValueError(f"workflow_not_allowed: {ref.workflow}")
    ranked = rank_model_ids([m.id for m in allowlist.models])
    # A tenant with no default model has none to give; otherwise the ranked pick, not the first listed.
    model_id = spec.model or ((ranked[0] if ranked else None) if allowlist.default_model else None)
    if model_id is None:
        raise ValueError("model_required: choose a model from the allowlist")
    if model_id not in {m.id for m in allowlist.models}:
        raise ValueError(f"model_not_allowed: {model_id}")
    provider, _, name = model_id.partition(":")

    gated = [t for t in spec.tools if offered[t].requires_approval]
    gated += [f"{ref.server}/{ref.tool}" for ref in spec.mcp_tools]
    settings = spec.model_settings
    try:
        return AgentSpec(
            name=spec.name,
            instructions=spec.instructions,
            model=ModelRef(provider=provider, name=name),
            tools=tuple(spec.tools),
            mcp_tools=tuple(McpToolRef(server=r.server, tool=r.tool) for r in spec.mcp_tools),
            knowledge_bases=tuple(KnowledgeBaseRef(id=kb) for kb in spec.knowledge_bases),
            workflow_tools=tuple(
                WorkflowToolRef(
                    workflow_id=callable_[r.workflow].row_id, name=r.name, description=r.description, mode=r.mode
                )
                for r in spec.workflow_tools
            ),
            memory=MemoryConfig() if spec.memory else None,
            model_settings=ModelSettings(
                temperature=settings.temperature if settings else None,
                max_tokens=settings.max_tokens if settings else None,
            ),
            approvals=ApprovalPolicy(tools=tuple(dict.fromkeys(gated))) if gated else None,
            output=None if spec.output_schema is None
            else OutputSpec(json_schema=spec.output_schema, mode=spec.output_mode),
            bot=spec.bot,
            supervision=spec.supervision,
            secrets=spec.secrets or (),
            connections=spec.connections or (),
        )
    except ValidationError as exc:
        raise _agent_invalid(exc) from None


# ------------------------------------------------------------------------------- workflow format


def _step_id(value: str) -> str:
    if not STEP_ID_RE.fullmatch(value):
        raise ValueError("step id must match ^[a-z][a-z0-9_]{0,31}$")
    if value in RESERVED_STEP_IDS or value.endswith("_pause"):
        raise ValueError(f"step id '{value}' is reserved")
    return value


class _Step(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        return _step_id(value)


class ArchitectAgentStep(_Step):
    """Run an agent. Give `prompt` (text with `{{input}}`, `{{previous}}`, `{{steps.<id>}}` placeholders) or `input`
    (an object of literals, `{"$ref": "steps.x.output.y"}` and `{"$template": ...}` values; a single string value
    is the agent's whole prompt). `next` is a step id or "end"; absent means the following step."""

    kind: Literal["agent"] = "agent"
    agent: str
    prompt: str | None = Field(default=None, min_length=1, max_length=4000)
    input: dict[str, Any] | None = None
    next: str | None = None

    @field_validator("agent")
    @classmethod
    def _agent(cls, value: str) -> str:
        return _check_slug(value, "agent")  # type: ignore[return-value]

    @model_validator(mode="after")
    def _one_prompt(self) -> "ArchitectAgentStep":
        if (self.prompt is None) == (self.input is None):
            raise ValueError("an agent step needs exactly one of prompt and input")
        return self


class ArchitectBranch(_Step):
    """An agent step that is a branch of a parallel step: `prompt` or `input`, as in an agent step, and no `next`."""

    kind: Literal["agent"] = "agent"
    agent: str
    prompt: str | None = Field(default=None, min_length=1, max_length=4000)
    input: dict[str, Any] | None = None

    @field_validator("agent")
    @classmethod
    def _agent(cls, value: str) -> str:
        return _check_slug(value, "agent")  # type: ignore[return-value]

    @model_validator(mode="after")
    def _one_prompt(self) -> "ArchitectBranch":
        if (self.prompt is None) == (self.input is None):
            raise ValueError("an agent step needs exactly one of prompt and input")
        return self


# Why a `todo` step is open: a fixed list, so no text of an imported file travels in it.
TodoReason = Literal[
    "app_event_trigger", "binary_files", "branch_value_merge", "chat_trigger", "code_node", "condition_operator",
    "css_selector_extraction", "data_transform_missing", "error_trigger", "host_access", "http_binary_or_multipart",
    "http_credential_type", "interactive_form", "jinja_logic", "js_expression", "mcp_server_unbound",
    "mcp_tool_as_a_step", "media_generation", "merge_by_key_or_position", "mutable_variables", "retrieval_as_a_step", "runtime_variable",
    "secret_in_url_path", "service_adapter", "unmapped_node", "unreadable_reference", "vector_store_write",
    "wait_for_callback", "webhook_response",
]
TODO_REASONS: tuple[str, ...] = get_args(TodoReason)
# A node type identifier of another product ("n8n-nodes-base.code", "if-else"): no spaces, braces or colons.
SOURCE_NODE_TYPE_PATTERN = r"^[A-Za-z0-9@._/-]+$"


class ArchitectTodoStep(_Step):
    """An unfinished part of a workflow: what was there (`source_node_type`) and why it is open (`reason`). The draft
    saves; publishing is refused until the step is replaced. `next` is a step id or "end"; absent means the following
    step. It does nothing."""

    kind: Literal["todo"] = "todo"
    source_node_type: str = Field(min_length=1, max_length=100, pattern=SOURCE_NODE_TYPE_PATTERN)
    reason: TodoReason
    next: str | None = None


class _ArchitectWait(_Step):
    """A step that waits for a person: `prompt` (what they are asked) and exactly one of `timeout` (seconds or ISO
    8601, up to 90 days) and `deadline` (a time with an offset); either may be a whole-value `{{...}}` placeholder.
    With `on_timeout` "continue" the run goes to `timeout_next`."""

    prompt: str = Field(min_length=1, max_length=2000)
    timeout: Any = None
    deadline: Any = None
    timeout_next: str | None = None
    next: str | None = None

    @model_validator(mode="after")
    def _one_end(self) -> "_ArchitectWait":
        if (self.timeout is None) == (self.deadline is None):
            raise ValueError(f"step '{self.id}': a wait needs exactly one of timeout and deadline")
        return self


class ArchitectApprovalStep(_ArchitectWait):
    """Wait until a person approves. `on_timeout`: "fail" (default), "continue", or "approve" / "reject", which the
    platform then decides by itself."""

    kind: Literal["approval"] = "approval"
    on_timeout: Literal["fail", "continue", "approve", "reject"] = "fail"


class ArchitectInputStep(_ArchitectWait):
    """Wait until a person submits data that fits `resume_schema` (a JSON Schema object); it is the step's output under
    `data`. `on_timeout`: "fail" (default), "continue", or "default", which submits `default_data`."""

    kind: Literal["input"] = "input"
    resume_schema: dict[str, Any]
    on_timeout: Literal["fail", "continue", "default"] = "fail"
    default_data: dict[str, Any] | None = None


class ArchitectToolStep(_Step):
    """Call a tool. A param value is a literal, a whole-value `{{...}}` placeholder, `{"$ref": "steps.x.output.y"}`
    or `{"$template": <json with "{{ steps.x.output.y }}" strings>}`. `next` is a step id or "end"; absent means the
    following step, except for `workflow.return`, which ends the workflow."""

    kind: Literal["tool"] = "tool"
    tool: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    next: str | None = None
    on_error: Literal["fail", "continue"] = "fail"


class ArchitectMcpToolStep(_Step):
    """Call one tool of an enabled MCP server with fixed arguments; no model decides anything. `server` is an id of
    list_approved_tools.mcp_servers (left out only in an imported draft that nobody has bound, which is never
    published), `tool` one of its tools, `params` its arguments (values as in a tool step's params). `next` is a step id
    or "end"; absent means the following step."""

    kind: Literal["mcp_tool"] = "mcp_tool"
    server: str | None = Field(default=None, min_length=1, max_length=100)
    tool: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)
    next: str | None = None
    on_error: Literal["fail", "continue"] = "fail"


class ArchitectBranchStep(_Step):
    """Go to the first case whose `when` holds, else to `default`. A case is `{"when": <condition>, "next": <step id>}`;
    a condition is `{"op": "eq|ne|gt|lt|contains|exists", "left": <$ref or literal>, "right": <$ref or literal>}`
    or `{"all": [...]}`, `{"any": [...]}`, `{"not": <condition>}`."""

    kind: Literal["branch"] = "branch"
    cases: tuple[dict[str, Any], ...] = Field(min_length=1, max_length=8)
    default: str = Field(min_length=1, max_length=32)


class ArchitectSleepStep(_Step):
    """Wait durably, then continue: exactly one of `duration` (seconds or ISO 8601 such as "P3D", 1 s to 30 days)
    and `until` (an ISO 8601 time with an offset). Either may be a whole-value `{{...}}` placeholder, a `$ref` or a
    `$template`. `next` is a step id or "end"; absent means the following step."""

    kind: Literal["sleep"] = "sleep"
    duration: Any = None
    until: Any = None
    next: str | None = None

    @model_validator(mode="after")
    def _one_of(self) -> "ArchitectSleepStep":
        if (self.duration is None) == (self.until is None):
            raise ValueError("a sleep step needs exactly one of duration and until")
        return self


class ArchitectCallStep(_Step):
    """Run another published workflow as a child run and wait for it; its output is the step's output. `workflow` is
    an id of list_approved_tools.workflows, `params` its input (values as in a tool step's params), `version` pins a
    published version (absent: the latest one when the run starts). At most one of `timeout` (seconds or ISO 8601,
    up to 90 days) and `deadline` bounds the wait; `on_timeout` "continue" then goes to `timeout_next`."""

    kind: Literal["workflow"] = "workflow"
    workflow: str = Field(min_length=1, max_length=64)
    version: int | None = Field(default=None, ge=1)
    params: dict[str, Any] = Field(default_factory=dict)
    next: str | None = None
    on_error: Literal["fail", "continue"] = "fail"
    timeout: Any = None
    deadline: Any = None
    on_timeout: Literal["fail", "continue"] = "fail"
    timeout_next: str | None = None


def _branch_kind(value: Any) -> Any:
    """A parallel branch without `kind` is an agent branch (the format before other kinds were allowed)."""
    return value.get("kind", "agent") if isinstance(value, dict) else getattr(value, "kind", None)


ArchitectParallelBranch = Annotated[
    Union[
        Annotated[ArchitectBranch, Tag("agent")],
        Annotated[ArchitectToolStep, Tag("tool")],
        Annotated[ArchitectMcpToolStep, Tag("mcp_tool")],
        Annotated[ArchitectCallStep, Tag("workflow")],
        Annotated[ArchitectSleepStep, Tag("sleep")],
        Annotated[ArchitectTodoStep, Tag("todo")],
    ],
    Discriminator(_branch_kind),
]


class ArchitectParallelStep(_Step):
    """Run 2 to 4 branches at once; the step after it starts when all have finished. A branch is one agent, tool,
    mcp_tool, workflow, sleep or todo step without a `next`."""

    kind: Literal["parallel"] = "parallel"
    branches: tuple[ArchitectParallelBranch, ...] = Field(min_length=2, max_length=MAX_BRANCHES)


class ArchitectBody(BaseModel):
    """The steps one iteration of a loop runs, in the Architect step format: they run in list order unless one names a
    `next`; the last one (or `next` "end") ends the iteration. `start` is the first step when absent. A body takes
    agent, tool, mcp_tool, workflow, branch, sleep and todo steps and one level of nested loops; never approval, input or
    parallel steps."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: str | None = None
    steps: tuple["ArchitectBodyStep", ...] = Field(min_length=1)


class ArchitectInnerBody(BaseModel):
    """The body of a loop inside a loop body (the deepest level): no further loop."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: str | None = None
    steps: tuple["ArchitectLeafStep", ...] = Field(min_length=1)


class _ArchitectForeach(_Step):
    """Run `body` once per element of `items` (a `{"$ref": ...}` or a whole-value `{{...}}` placeholder of a list), at
    most `concurrency` at once. A longer list than `max_items` fails the step. A body step reads the element as
    `{"$ref": "loop.<this id>.item"}`. Output: the body results in item order."""

    kind: Literal["foreach"] = "foreach"
    items: Any
    max_items: int = Field(ge=1, le=MAX_LOOP_ITERATIONS)
    concurrency: int = Field(default=1, ge=1, le=MAX_FOREACH_CONCURRENCY)
    on_item_error: Literal["fail", "collect"] = "fail"
    next: str | None = None


class _ArchitectLoop(_Step):
    """Repeat `body` while `while` holds (checked before each iteration) or until `until` holds (checked after each),
    exactly one of them, at most `max_iterations` times. `state` is the first loop state and `carry` the next one,
    read in the body as `{"$ref": "loop.<this id>.state.<field>"}`. Output: iterations, exited, last, state."""

    model_config = ConfigDict(extra="forbid", frozen=True, serialize_by_alias=True, validate_by_alias=True)

    kind: Literal["loop"] = "loop"
    while_: dict[str, Any] | None = Field(default=None, alias="while")
    until: dict[str, Any] | None = None
    max_iterations: int = Field(ge=1, le=MAX_LOOP_ITERATIONS)
    on_max_iterations: Literal["fail", "exit"] = "fail"
    state: dict[str, Any] | None = None
    carry: dict[str, Any] | None = None
    next: str | None = None


class ArchitectForeachStep(_ArchitectForeach):
    __doc__ = _ArchitectForeach.__doc__
    body: ArchitectBody


class ArchitectLoopStep(_ArchitectLoop):
    __doc__ = _ArchitectLoop.__doc__
    body: ArchitectBody


class ArchitectInnerForeachStep(_ArchitectForeach):
    __doc__ = _ArchitectForeach.__doc__
    body: ArchitectInnerBody


class ArchitectInnerLoopStep(_ArchitectLoop):
    __doc__ = _ArchitectLoop.__doc__
    body: ArchitectInnerBody


ArchitectLeafStep = Annotated[
    Union[
        ArchitectAgentStep, ArchitectToolStep, ArchitectBranchStep, ArchitectSleepStep, ArchitectCallStep,
        ArchitectTodoStep, ArchitectMcpToolStep,
    ],
    Field(discriminator="kind"),
]
ArchitectBodyStep = Annotated[
    Union[
        ArchitectAgentStep, ArchitectToolStep, ArchitectBranchStep, ArchitectSleepStep, ArchitectCallStep,
        ArchitectTodoStep, ArchitectInnerForeachStep, ArchitectInnerLoopStep, ArchitectMcpToolStep,
    ],
    Field(discriminator="kind"),
]

ArchitectStep = Annotated[
    Union[
        ArchitectAgentStep, ArchitectParallelStep, ArchitectToolStep, ArchitectBranchStep, ArchitectSleepStep,
        ArchitectCallStep, ArchitectForeachStep, ArchitectLoopStep, ArchitectApprovalStep, ArchitectInputStep,
        ArchitectTodoStep, ArchitectMcpToolStep,
    ],
    Field(discriminator="kind"),
]

for _model in (
    ArchitectInnerBody, ArchitectInnerForeachStep, ArchitectInnerLoopStep, ArchitectBody, ArchitectForeachStep,
    ArchitectLoopStep,
):
    _model.model_rebuild()


def nested_steps(step: Any) -> list[Any]:
    """The steps inside a step: a parallel step's branches or a loop's body (models or raw dicts)."""
    read = step.get if isinstance(step, dict) else lambda name: getattr(step, name, None)
    body = read("body")
    if body is None:
        inner = read("branches")
    else:
        inner = body.get("steps") if isinstance(body, dict) else getattr(body, "steps", None)
    return list(inner) if isinstance(inner, (list, tuple)) else []


def walk_architect_steps(steps: Iterable[Any]) -> Iterator[Any]:
    """Every step at every depth (parallel branches and loop bodies), depth first in list order."""
    for step in steps:
        yield step
        yield from walk_architect_steps(nested_steps(step))


class ArchitectWorkflowSpec(BaseModel):
    """The workflow format the Architect may write: 1 up to the platform's step cap (`workflows.MAX_STEPS`; parallel
    branches and loop body steps count) of kind agent, tool, mcp_tool, workflow, branch, sleep, parallel (2 to 4 branches),
    foreach, loop, approval, input or todo. Steps run in list order unless a step names a `next` (or a branch picks
    one). No code or evaluate steps. Without `input_schema` the workflow takes `{input: string}` and prompts and tool params may use
    `{{input}}`, `{{previous}}` and `{{steps.<id>}}`; with `input_schema` (an object schema) a step reads
    `input.<field>` through `$ref` / `$template`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=80)
    id: str | None = None
    description: str = Field(default="", max_length=300)
    input_description: str = Field(default="The text to work on.", max_length=300)
    input_schema: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    # How long one run may live (`limits.max_run_duration`: seconds or ISO 8601, at most 365 days); the compiled
    # workflow's own validation bounds it.
    max_run_duration: int | str | None = None
    steps: tuple[ArchitectStep, ...] = Field(min_length=1, max_length=MAX_STEPS)

    @field_validator("steps", mode="before")
    @classmethod
    def _step_count(cls, value: Any) -> Any:
        """Same rule and message as the platform's WorkflowSpec: every step at every depth counts."""
        if isinstance(value, (list, tuple)) and value:
            total = sum(1 for _ in walk_architect_steps(value))
            if total > MAX_STEPS:
                raise ValueError(f"a workflow has at most {MAX_STEPS} steps, got {total}")
        return value

    @field_validator("id")
    @classmethod
    def _id(cls, value: str | None) -> str | None:
        return _check_id(value)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name cannot be blank")
        return value.strip()

    @model_validator(mode="after")
    def _unique_ids(self) -> "ArchitectWorkflowSpec":
        seen: set[str] = set()
        for step in walk_architect_steps(self.steps):
            if step.id in seen:
                raise ValueError(f"duplicate step id: {step.id}")
            seen.add(step.id)
        return self


def _ref(key: str, previous: str | None, known: set[str]) -> dict[str, str]:
    """The `$ref` of one placeholder, or ValueError("unknown_placeholder: {{key}}")."""
    if not _VALID_PLACEHOLDER.fullmatch(key):
        raise ValueError(f"unknown_placeholder: {{{{{key}}}}}")
    if key == "input":
        return {"$ref": "input.input"}
    if key == "previous":
        if previous is None:
            raise ValueError("unknown_placeholder: {{previous}} (there is no previous step here)")
        return {"$ref": f"steps.{previous}.output"}
    step_id = key.removeprefix("steps.")
    if step_id not in known:
        raise ValueError(f"unknown_placeholder: {{{{{key}}}}} (no earlier step '{step_id}')")
    return {"$ref": f"steps.{step_id}.output"}


def _prompt_input(prompt: str, previous: str | None, known: set[str]) -> dict[str, Any]:
    """A prompt as a step input. A prompt that is exactly one placeholder passes that value as it is;
    a prompt with text around its placeholders is passed as `{"instruction": <text>, <placeholder>: <value>}`
    so the agent receives the text and each value by the name the text uses."""
    tokens = list(_PLACEHOLDER.finditer(prompt))
    if "{{" in _PLACEHOLDER.sub("", prompt) or "}}" in _PLACEHOLDER.sub("", prompt):
        raise ValueError("unknown_placeholder: unbalanced braces in the prompt")
    if not tokens:
        return {"prompt": prompt}
    keys = [m.group(1) for m in tokens]
    refs = {key: _ref(key, previous, known) for key in dict.fromkeys(keys)}
    if len(tokens) == 1 and tokens[0].group(0) == prompt.strip():
        return {"prompt": refs[keys[0]]}
    return {"instruction": prompt, **refs}


def _params_input(params: dict[str, Any], previous: str | None, known: set[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in params.items():
        if isinstance(value, str) and "{{" in value:
            match = _PLACEHOLDER.fullmatch(value.strip())
            if match is None:
                raise ValueError(
                    f"placeholder_not_whole_value: param '{key}' must be exactly one placeholder "
                    "(or use {\"$template\": \"text {{ steps.x.output.y }}\"} to mix text and references)")
            out[key] = _ref(match.group(1), previous, known)
        else:
            out[key] = value
    return out


def added_todos(compiled: Mapping[str, Any], draft: Mapping[str, Any] | None) -> list[str]:
    """The ids of the placeholder (`todo`) steps of a compiled workflow that the stored `draft` does not already hold
    with the same content. A model keeps or replaces a todo; it does not write one."""

    def placeholders(spec: Mapping[str, Any]) -> dict[str, Any]:
        found: dict[str, Any] = {}
        pending = list(spec.get("steps") or ())
        while pending:
            step = pending.pop(0)
            if step.get("tool_id") == TODO_TOOL_ID:
                found[step["id"]] = step.get("input")
            body = step.get("body")
            if body:
                pending[:0] = body.get("steps") or ()
        return found

    held = placeholders(draft or {})
    return [step_id for step_id, value in placeholders(compiled).items() if held.get(step_id) != value]


def _built(cls: type[BaseModel], **fields: Any) -> Any:
    """A platform step (or spec), or ValueError("workflow_invalid: ...") with the platform's own message."""
    try:
        return cls(**fields)
    except ValidationError as exc:
        problems = "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())
        raise ValueError(f"workflow_invalid: {problems}") from None


class _Compiler:
    """The state of one `compile_workflow`: what the allowlist offers and every step id of the definition."""

    def __init__(self, spec: ArchitectWorkflowSpec, allowlist: Allowlist) -> None:
        self.tools = {t.id for t in allowlist.tools}
        self.mcp = {s.id: set(s.tools) for s in allowlist.mcp_servers}
        self.agents = {a.id: a for a in allowlist.agents}
        self.workflows = {w.id: w for w in allowlist.workflows}
        self.ids = {step.id for step in walk_architect_steps(spec.steps)}

    def agent_uuid(self, slug: str) -> UUID:
        found = self.agents.get(slug)
        if found is None or found.row_id is None:
            raise ValueError(f"agent_not_allowed: {slug}")
        return UUID(found.row_id)

    def named(self, value: str | None, field: str) -> str | None:
        if value is not None and value not in self.ids:
            raise ValueError(f"unknown_step: {field} '{value}' is not a step of this workflow")
        return value

    def target(self, value: str | None, following: str | None, default_end: bool = False) -> str | None:
        """The compiled `next`: the step named, None for "end", else the following step."""
        if value is None:
            return None if default_end else following
        return None if value == END else self.named(value, "next")

    def graph(self, items: tuple[Any, ...], previous: str | None, known: set[str]) -> tuple[list[Any], str | None]:
        """The platform steps of one graph (the top level or a loop body), and the step `{{previous}}` names after
        it. `known` gains the ids a later step may name in a placeholder."""
        out: list[Any] = []
        for i, step in enumerate(items):
            following = items[i + 1].id if i + 1 < len(items) else None
            if isinstance(step, ArchitectParallelStep):
                if following is None:
                    raise ValueError("parallel_needs_following_step: a parallel step joins at the step after it")
                out.append(ParallelStep(id=step.id, branches=tuple(b.id for b in step.branches), join=following))
                for branch in step.branches:
                    if getattr(branch, "next", None) is not None:
                        raise ValueError(
                            f"branch_next_not_allowed: {branch.id} (a parallel branch ends at the join; leave next out)")
                    out.append(self.step(branch, None, previous, known, branch=True))
                known.update(b.id for b in step.branches)
                previous = None  # the step after a parallel reads {{steps.<branch>}}, not {{previous}}
                continue
            out.append(self.step(step, following, previous, known))
            if isinstance(step, ArchitectBranchStep):
                previous = None
                continue
            known.add(step.id)  # a sleep's output is readable as steps.<id>.output.woke_at
            # {{previous}} stays the answer before a wait that yields no work of its own (a sleep, an approval)
            if not isinstance(step, (ArchitectSleepStep, ArchitectApprovalStep)):
                previous = step.id
        return out, previous

    def step(
        self, step: Any, following: str | None, previous: str | None, known: set[str], *, branch: bool = False
    ) -> Any:
        """One step that is not a parallel step. `branch`: it is a parallel branch, which has no `next`."""

        def after(value: str | None, default_end: bool = False) -> str | None:
            return None if branch else self.target(value, following, default_end)

        if isinstance(step, (ArchitectAgentStep, ArchitectBranch)):
            return AgentStep(
                id=step.id, agent_id=self.agent_uuid(step.agent), next=after(getattr(step, "next", None)),
                input=_prompt_input(step.prompt, previous, known) if step.prompt is not None else step.input,
            )
        if isinstance(step, ArchitectToolStep):
            if is_denied_tool(step.tool) or step.tool not in self.tools:
                raise ValueError(f"tool_not_allowed: {step.tool}")
            return ToolStep(
                id=step.id, tool_id=step.tool, next=after(step.next, step.tool == RETURN_TOOL_ID),
                input=_params_input(step.params, previous, known), on_error=step.on_error,
            )
        if isinstance(step, ArchitectMcpToolStep):
            if step.server is not None and step.tool not in self.mcp.get(step.server, ()):
                raise ValueError(f"mcp_tool_not_allowed: {step.server}/{step.tool}")
            return _built(
                McpToolStep, id=step.id, server=step.server, tool=step.tool, next=after(step.next),
                input=_params_input(step.params, previous, known), on_error=step.on_error,
            )
        if isinstance(step, ArchitectCallStep):
            found = self.workflows.get(step.workflow)
            if found is None or found.row_id is None:
                raise ValueError(f"workflow_not_allowed: {step.workflow}")
            self.named(step.timeout_next, "timeout_next")
            wait = {k: v for k, v in (("timeout", step.timeout), ("deadline", step.deadline)) if v is not None}
            return _built(
                SubWorkflowStep, id=step.id, workflow_id=UUID(found.row_id), version=step.version,
                next=after(step.next), input=_params_input(step.params, previous, known),
                on_error=step.on_error, on_timeout=step.on_timeout, timeout_next=step.timeout_next,
                **_params_input(wait, previous, known),
            )
        if isinstance(step, ArchitectSleepStep):
            kind = "duration" if step.duration is not None else "until"
            value = step.duration if step.duration is not None else step.until
            return _built(SleepStep, id=step.id, next=after(step.next), **_params_input({kind: value}, previous, known))
        if isinstance(step, ArchitectTodoStep):
            return ToolStep(
                id=step.id, tool_id=TODO_TOOL_ID, next=after(step.next),
                input={"source_node_type": step.source_node_type, "reason": step.reason},
            )
        if isinstance(step, ArchitectBranchStep):
            cases = tuple(
                {**c, "next": self.target(c.get("next"), None)}
                if isinstance(c, dict) and c.get("next") is not None else c
                for c in step.cases
            )
            self.named(step.default, "default")
            return BranchStep(id=step.id, cases=cases, default=step.default)
        if isinstance(step, (ArchitectApprovalStep, ArchitectInputStep)):
            self.named(step.timeout_next, "timeout_next")
            wait = {k: v for k, v in (("timeout", step.timeout), ("deadline", step.deadline)) if v is not None}
            extra: dict[str, Any] = {}
            if isinstance(step, ArchitectInputStep):
                extra["resume_schema"] = step.resume_schema
                if step.default_data is not None:
                    extra["default_data"] = step.default_data
            return _built(
                InputStep if isinstance(step, ArchitectInputStep) else ApprovalStep,
                id=step.id, prompt=step.prompt, next=after(step.next), on_timeout=step.on_timeout,
                timeout_next=step.timeout_next, **_params_input(wait, previous, known), **extra,
            )
        return self.loop(step, after(step.next), previous, known)

    def loop(self, step: Any, next_id: str | None, previous: str | None, known: set[str]) -> Any:
        """A foreach or loop step. Its body sees the steps before the loop and its own; nothing after the loop sees a
        body step. `carry` is read after the body, so its {{previous}} is the body's."""
        inside = set(known)
        body_steps, last = self.graph(step.body.steps, None, inside)
        start = self.named(step.body.start, "body start") or step.body.steps[0].id
        body = {"start": start, "steps": tuple(body_steps)}
        if isinstance(step, _ArchitectForeach):
            return _built(
                ForeachStep, id=step.id, next=next_id, items=_params_input({"items": step.items}, previous, known)["items"],
                max_items=step.max_items, concurrency=step.concurrency, on_item_error=step.on_item_error, body=body,
            )
        fields = {
            "while": step.while_,
            "until": step.until,
            "state": None if step.state is None else _params_input(step.state, previous, known),
            "carry": None if step.carry is None else _params_input(step.carry, last, inside),
        }
        return _built(
            LoopStep, id=step.id, next=next_id, max_iterations=step.max_iterations,
            on_max_iterations=step.on_max_iterations, body=body,
            **{name: value for name, value in fields.items() if value is not None},
        )


def default_input_schema(description: str) -> dict[str, Any]:
    """The input of a workflow that states no `input_schema`: one text, `{input: string}`."""
    return {
        "type": "object",
        "properties": {"input": {"type": "string", "description": description}},
        "required": ["input"],
        "additionalProperties": False,
    }


def compile_workflow(
    spec: ArchitectWorkflowSpec, allowlist: Allowlist, draft: Mapping[str, Any] | None = None
) -> WorkflowSpec:
    """The full `WorkflowSpec` for a restricted spec, input schema `{input: string}`. An agent step
    must name an agent of `allowlist.agents` (with a row id), a tool step a tool of `allowlist.tools`;
    otherwise ValueError("tool_not_allowed: <id>") or ("agent_not_allowed: <id>"). A parallel step
    joins at the step after it, so it cannot be last. A todo step compiles to the placeholder tool step
    `import.todo`, which saves and never publishes. Pure: the same input gives the same spec.

    `draft` is the stored draft this one replaces (None: a new workflow): what the format has no field for, its
    `permissions` and its limits other than `max_run_duration`, is kept from it."""
    steps, _previous = _Compiler(spec, allowlist).graph(spec.steps, None, set())
    input_schema = spec.input_schema or default_input_schema(spec.input_description)
    limits = {k: v for k, v in ((draft or {}).get("limits") or {}).items() if k != "max_run_duration"}
    if spec.max_run_duration is not None:
        limits["max_run_duration"] = spec.max_run_duration
    return _built(
        WorkflowSpec,
        name=spec.name,
        description=spec.description,
        input_schema=input_schema,
        output_schema=spec.output_schema,
        steps=tuple(steps),
        start=spec.steps[0].id,
        limits=limits or None,
        permissions=(draft or {}).get("permissions"),
    )


__all__ = [
    "ArchitectApprovalStep",
    "ArchitectBody",
    "ArchitectForeachStep",
    "ArchitectInnerBody",
    "ArchitectInnerForeachStep",
    "ArchitectInnerLoopStep",
    "ArchitectInputStep",
    "ArchitectMcpToolStep",
    "ArchitectLoopStep",
    "ArchitectTodoStep",
    "SOURCE_NODE_TYPE_PATTERN",
    "TODO_REASONS",
    "TodoReason",
    "nested_steps",
    "walk_architect_steps",
    "added_todos",
    "AGENT_ID_PATTERN",
    "as_uuid",
    "ARCHITECT_DENIED_TOOL_PREFIXES",
    "ARCHITECT_PLATFORM_TOOL_IDS",
    "CONTROL_LIST_TOOL_ID",
    "CONTROL_TOOL_PREFIX",
    "control_tool_name",
    "BUILTIN_ONLY_TOOL_PREFIXES",
    "Allowlist",
    "AllowlistAgent",
    "AllowlistKnowledgeBase",
    "AllowlistMcpServer",
    "AllowlistModel",
    "AllowlistTool",
    "AllowlistWorkflow",
    "ArchitectAgentSpec",
    "ArchitectAgentStep",
    "ArchitectBranch",
    "ArchitectBranchStep",
    "ArchitectCallStep",
    "ArchitectMcpTool",
    "ArchitectModelSettings",
    "ArchitectParallelStep",
    "ArchitectSleepStep",
    "ArchitectToolStep",
    "ArchitectWorkflowTool",
    "ArchitectWorkflowSpec",
    "ARCHITECT_GATED_TOOL_IDS",
    "ARCHITECT_STATED_SECTIONS",
    "ARCHITECT_WRITTEN_SECTIONS",
    "ARCHITECT_HANDOFF_TOOL_IDS",
    "ARCHITECT_IMPORT_TOOL_IDS",
    "ARCHITECT_READ_TOOL_IDS",
    "DESIGN_KB_NAME",
    "SEARCH_DESIGN_KNOWLEDGE_TOOL_ID",
    "ARCHITECT_TOOL_IDS",
    "GATED_TOOL_IDS",
    "RESERVED_AGENT_IDS",
    "compile_agent",
    "compile_workflow",
    "default_input_schema",
    "WORKFLOW_ONLY_TOOL_IDS",
    "WORKFLOW_STEP_TOOL_IDS",
    "is_denied_tool",
    "offer_tool",
    "GENERIC_IDS",
    "is_generic_id",
    "slugify",
    "ungated_architect_tools",
]
