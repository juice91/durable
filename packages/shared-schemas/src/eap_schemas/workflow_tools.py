"""Workflows as tools: an agent spec lists published workflows of its tenant that the model may call like tools.

The model sees one tool per ref, `<name>(<the workflow's input schema>)`. A call starts the workflow as a CHILD run of
the agent run (the same machinery a `workflow` step uses), so the child has its own events, trace, approvals, inputs and
recovery. Two modes:

- `wait` (default): the call returns the workflow's output, `{run_id, status: "completed", output}`; approvals and input
  steps inside the workflow appear in the inbox and the call waits for them. Past `timeout_seconds` the child is
  cancelled and the model gets a tool error.
- `background`: the call returns `{run_id, status: "started"}` as soon as the child has started; the agent does not see
  the result. For long-running workflows.

The worker side lives in `eap_worker.workflow_tools`; the publish checks (workflow exists, not archived, version exists,
input schema is an object, names do not collide) in `eap_run_store.agent_checks`. Publishing also requires the caller to
be allowed to `run` each referenced workflow (API service layer).

Dumps leave out every default, so a spec that lists refs with defaults has the shortest JSON and a stable
`canonical_spec_hash`; a spec without refs is unchanged (the `workflow_tools` key is omitted while empty).
"""

from __future__ import annotations

import re
import uuid
from typing import Any, Literal

from pydantic import Field, field_validator, model_serializer

from eap_schemas._omit import OmitNoneModel
from eap_schemas.agent_tools import AGENT_TOOL_NAME_PATTERN, LATEST
from eap_schemas.workflow_scope import CHILD_RUN_NAMESPACE

_NAME_RE = re.compile(AGENT_TOOL_NAME_PATTERN)
MAX_WORKFLOW_TOOLS_PER_AGENT = 8
WAIT = "wait"
BACKGROUND = "background"
DEFAULT_WORKFLOW_TIMEOUT_SECONDS = 300
# A workflow may wait for a person (approval or input step), so the cap is a day, not the hour agent tools have.
MAX_WORKFLOW_TIMEOUT_SECONDS = 86_400
DEFAULT_WORKFLOW_MAX_CALLS_PER_RUN = 5
MAX_WORKFLOW_CALLS_PER_RUN_LIMIT = 20
MAX_WORKFLOW_DESCRIPTION_CHARS = 1000

# Stable error codes (publish refusals and call-time tool errors).
WORKFLOW_TOOL_UNKNOWN_WORKFLOW = "workflow_tool_unknown_workflow"
WORKFLOW_TOOL_ARCHIVED = "workflow_tool_workflow_archived"
WORKFLOW_TOOL_NOT_PUBLISHED = "workflow_tool_not_published"
WORKFLOW_TOOL_VERSION_NOT_FOUND = "workflow_tool_version_not_found"
WORKFLOW_TOOL_INPUT_SCHEMA = "workflow_tool_input_schema"
WORKFLOW_TOOL_NAME_CONFLICT = "workflow_tool_name_conflict"
WORKFLOW_TOOL_FORBIDDEN = "workflow_tool_forbidden"
WORKFLOW_TOOL_DEPTH_EXCEEDED = "workflow_tool_depth_exceeded"
WORKFLOW_TOOL_MAX_CALLS = "workflow_tool_max_calls"
WORKFLOW_TOOL_INPUT_INVALID = "workflow_tool_input_invalid"
WORKFLOW_TOOL_TIMEOUT = "workflow_tool_timeout"
WORKFLOW_TOOL_FAILED = "workflow_tool_failed"
WORKFLOW_TOOL_CANCELLED = "workflow_tool_cancelled"
WORKFLOW_TOOL_NEEDS_PERSON = "workflow_tool_needs_person"


class WorkflowToolRef(OmitNoneModel):
    """One published workflow the model may call. `name` (None: derived from the workflow's name,
    `workflow_tool_default_name`), `description` (None: derived from the workflow) and the defaults of `version`,
    `mode`, `timeout_seconds` and `max_calls_per_run` are left out of every dump."""

    workflow_id: str = Field(description="Id (UUID) of a published, non-archived workflow of the same tenant")
    name: str | None = Field(default=None, description="Tool name the model sees (default: derived from the workflow's name)")
    description: str | None = Field(default=None, max_length=MAX_WORKFLOW_DESCRIPTION_CHARS)
    version: int | Literal["latest"] = Field(
        default=LATEST, description="`latest` published version (resolved once per call) or a pinned version"
    )
    mode: Literal["wait", "background"] = Field(
        default=WAIT, description="`wait`: return the workflow's output; `background`: return a run reference at once"
    )
    timeout_seconds: int = Field(
        default=DEFAULT_WORKFLOW_TIMEOUT_SECONDS, ge=1, le=MAX_WORKFLOW_TIMEOUT_SECONDS,
        description="How long a `wait` call waits, approvals included (ignored by `background`)",
    )
    max_calls_per_run: int = Field(
        default=DEFAULT_WORKFLOW_MAX_CALLS_PER_RUN, ge=1, le=MAX_WORKFLOW_CALLS_PER_RUN_LIMIT
    )

    @field_validator("workflow_id", mode="before")
    @classmethod
    def _uuid(cls, v: Any) -> str:
        if isinstance(v, uuid.UUID):
            return str(v)
        if isinstance(v, str):
            try:
                return str(uuid.UUID(v))
            except ValueError:
                pass
        raise ValueError("workflow_id must be a UUID")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        if v is not None and not _NAME_RE.fullmatch(v):
            raise ValueError(f"name must match {AGENT_TOOL_NAME_PATTERN}")
        return v

    @field_validator("description")
    @classmethod
    def _description(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @field_validator("version", mode="before")
    @classmethod
    def _version(cls, v: Any) -> Any:
        if isinstance(v, bool) or (isinstance(v, float) and not v.is_integer()):
            raise ValueError("version must be `latest` or a positive integer")
        if isinstance(v, int) and v < 1:
            raise ValueError("version must be `latest` or a positive integer")
        if isinstance(v, str) and v != LATEST:
            raise ValueError("version must be `latest` or a positive integer")
        return v

    @model_serializer(mode="wrap")
    def _omit_defaults(self, handler):
        data = handler(self)
        if isinstance(data, dict):
            for name in ("name", "description"):
                if getattr(self, name) is None:
                    data.pop(name, None)
            defaults = {
                "version": LATEST, "mode": WAIT, "timeout_seconds": DEFAULT_WORKFLOW_TIMEOUT_SECONDS,
                "max_calls_per_run": DEFAULT_WORKFLOW_MAX_CALLS_PER_RUN,
            }
            for name, default in defaults.items():
                if getattr(self, name) == default:
                    data.pop(name, None)
        return data


def workflow_tool_default_name(workflow_name: str | None, workflow_id: str) -> str:
    """The tool name derived from the workflow's name: lower case, every run of characters outside `[a-z0-9]` an
    underscore, a leading digit prefixed with `workflow_`, cut to 41 characters. A name with nothing usable (or an
    unknown workflow) gives `workflow_<first 8 hex of the id>`."""
    fallback = f"workflow_{workflow_id.replace('-', '')[:8]}"
    slug = re.sub(r"[^a-z0-9]+", "_", (workflow_name or "").lower()).strip("_")
    if not slug:
        return fallback
    if not slug[0].isalpha():
        slug = f"workflow_{slug}"
    slug = slug[:41].rstrip("_")
    return slug if _NAME_RE.fullmatch(slug) else fallback


def tool_parameters_schema(input_schema: Any) -> dict[str, Any] | None:
    """The workflow's input schema as the tool's parameters, or None when it cannot be one: a tool's arguments are an
    object, so the schema must say `type: object` or say nothing about the type."""
    if not isinstance(input_schema, dict):
        return None
    kind = input_schema.get("type")
    if kind is None:
        return {"type": "object", **input_schema}
    return dict(input_schema) if kind == "object" else None


def workflow_tool_child_run_id(run_id: str, tool_call_id: str) -> str:
    """The child run id (and DBOS workflow id) of one workflow-tool call: uuid5 of `{run_id}:workflow_tool:{call}`, in
    the namespace workflow steps use. Stable across replays."""
    return str(uuid.uuid5(CHILD_RUN_NAMESPACE, f"{run_id}:workflow_tool:{tool_call_id}"))


def check_workflow_tool_refs(refs: tuple[WorkflowToolRef, ...]) -> None:
    """At most MAX_WORKFLOW_TOOLS_PER_AGENT, one ref per workflow, unique explicit names (AgentSpec validator)."""
    if len(refs) > MAX_WORKFLOW_TOOLS_PER_AGENT:
        raise ValueError(f"at most {MAX_WORKFLOW_TOOLS_PER_AGENT} workflow tools per agent")
    workflows: set[str] = set()
    names: set[str] = set()
    for ref in refs:
        if ref.workflow_id in workflows:
            raise ValueError(f"duplicate workflow tool: {ref.workflow_id}")
        workflows.add(ref.workflow_id)
        if ref.name is not None:
            if ref.name in names:
                raise ValueError(f"duplicate workflow tool name: {ref.name}")
            names.add(ref.name)


__all__ = [
    "BACKGROUND",
    "DEFAULT_WORKFLOW_MAX_CALLS_PER_RUN",
    "DEFAULT_WORKFLOW_TIMEOUT_SECONDS",
    "LATEST",
    "MAX_WORKFLOW_CALLS_PER_RUN_LIMIT",
    "MAX_WORKFLOW_TIMEOUT_SECONDS",
    "MAX_WORKFLOW_TOOLS_PER_AGENT",
    "WAIT",
    "WORKFLOW_TOOL_ARCHIVED",
    "WORKFLOW_TOOL_CANCELLED",
    "WORKFLOW_TOOL_DEPTH_EXCEEDED",
    "WORKFLOW_TOOL_FAILED",
    "WORKFLOW_TOOL_FORBIDDEN",
    "WORKFLOW_TOOL_INPUT_INVALID",
    "WORKFLOW_TOOL_INPUT_SCHEMA",
    "WORKFLOW_TOOL_MAX_CALLS",
    "WORKFLOW_TOOL_NAME_CONFLICT",
    "WORKFLOW_TOOL_NEEDS_PERSON",
    "WORKFLOW_TOOL_NOT_PUBLISHED",
    "WORKFLOW_TOOL_TIMEOUT",
    "WORKFLOW_TOOL_UNKNOWN_WORKFLOW",
    "WORKFLOW_TOOL_VERSION_NOT_FOUND",
    "WorkflowToolRef",
    "check_workflow_tool_refs",
    "tool_parameters_schema",
    "workflow_tool_child_run_id",
    "workflow_tool_default_name",
]
