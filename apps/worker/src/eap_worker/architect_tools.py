"""The Architect's read and draft tools (Task 3): registry tools in the `architect.` namespace.

They run inside the Architect agent's run, in the worker, over the app database with the run's tenant
(`ctx.deps.tenant_id`); never through HTTP to our own API.

Read tools (no approval): `architect.list_approved_tools`, `list_created_agents`,
`list_agent_versions`, `list_created_workflows`, `list_workflow_versions`,
`list_workflow_step_kinds`, `search_design_knowledge` (logic in `eap_worker.design_knowledge`). Draft tools (no approval, a draft is inert): `architect.save_agent`,
`architect.save_workflow`. Gated tools (listed in the Architect's `approvals.tools`, so every call
waits for a person): `architect.publish_agent`, `restore_agent_version`, `archive_agent`,
`publish_workflow`, `restore_workflow_version`, `archive_workflow`, `set_workflow_schedule`, and the test-suite
tools `create_eval_suite`, `add_eval_case`, `attach_scorer`, `start_eval_run` (logic in `eap_worker.architect_evals`;
`list_eval_suites` and `get_eval_run` are their ungated reads), and the MCP server tools `install_mcp_server`,
`connect_mcp_server`, `set_mcp_server_state` (logic in `eap_worker.architect_mcp`, which calls the control plane;
`list_mcp_catalog` and `list_mcp_servers` are their ungated reads).

The gated tools hold no logic of their own: publish, restore and archive are the functions of
`eap_run_store.definitions`, the same ones the API routes call, run in one transaction with the
tenant of the run. Schedules go through `eap_run_store.ScheduleStore`. The approval summary of a gated
call (`approval_summary_text`) comes from a rolled-back dry run of that same function, so the card
shows exactly the warnings, versions, referencing workflows and schedules the real call would meet.

Rules every tool follows:

- Ids in tool inputs and outputs are slugs (`agents.slug`, `workflows.slug`); a listing also gives each definition's
  `uuid`, and any tool that takes an `id` takes either (a save by uuid updates that definition).
- A tool never raises for a problem the model can fix: it returns `{"error": {"code", "message"}}`.
- The Architect edits only what the Architect made: a definition is the Architect's when it has a
  slug (only these tools and the Architect page set one). It never edits a built-in agent or the
  reserved slugs (`architect`, `architect-drafter`, ...), and when the latest version of a
  definition has no `created_via` starting with `architect` (someone edited it by hand) a save
  returns `{"status": "needs_confirmation", "reason": "edited_by_hand"}` and writes nothing until
  it is called again with `confirm: true`.
- A save writes only the draft (`draft_spec`); the version with `created_via = architect:<run_id>`
  comes from the gated publish tool.

The functions with an `engine` argument hold the logic (and are what the tests call); the registered
tools are thin wrappers that take the engine from `get_runtime()`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Callable, Collection
from datetime import datetime, timezone
from typing import Any, TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic_ai import RunContext
from pydantic import BaseModel, ValidationError
from sqlalchemy import false, not_, select, text
from sqlalchemy import insert as sql_insert
from sqlalchemy import update as sql_update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.expression import Insert, Select, Update

from eap_run_store import KnowledgeStore, RevisionMismatch, ScheduleNameConflict, ScheduleStore, definitions
from eap_iam import ResourceRef, enforcement_requested, supports_grants
from eap_run_store.agent_checks import PublishProblem, agent_secret_warnings, model_setting_problems, publish_problems
from eap_run_store.definitions import CHANGED_SINCE_APPROVAL
from eap_run_store.definition_errors import DefinitionConflict, DefinitionError, DefinitionUnavailable
from eap_run_store.definition_tables import BY_KIND
from eap_run_store.mcp_publish import McpListings
from eap_runtime import RunDeps, ToolRegistry, run_side_effect
from eap_schemas.secrets import SecretArguments
from eap_secrets.redaction import MASK_IN_INPUT, mask_in_input
from eap_worker.card_binding import UNBOUND_CARD_MESSAGE, approved_binding, approved_originals
from eap_worker.grants import policy_engine
from eap_worker.guarded_call import agent_call_key
from eap_worker.resource_links import link_created
from eap_schemas import AgentSpec, reserved_tool_name_conflicts
from eap_schemas.workflows import MAX_LOOP_ITERATIONS, MAX_STEPS, WorkflowSpec
from eap_schemas.architect import (
    ARCHITECT_GATED_TOOL_IDS,
    RESERVED_AGENT_IDS,
    Allowlist,
    ARCHITECT_STATED_SECTIONS,
    ArchitectAgentSpec,
    ArchitectModelSettings,
    ArchitectWorkflowSpec,
    added_todos,
    compile_agent,
    compile_workflow,
    as_uuid,
    is_generic_id,
    slugify,
)

from eap_worker import architect_evals, architect_mcp
from eap_worker.architect_allowlist import approved_for_tenant
from eap_worker.import_resolution import resolution_guard, resolution_of
from eap_worker.mcp_listing import mcp_listings
from eap_worker.preflight import Preflight, refused
from eap_worker.read_only import is_read_only, refusal
from eap_worker.tool_calling_reports import tool_calling_reports
from eap_worker.system_context import snapshot_hash_of

log = logging.getLogger("eap_worker.architect_tools")

ARCHITECT_MARKER_PREFIX = "architect"
TOOL_IDS = (
    "architect.list_approved_tools",
    "architect.list_created_agents",
    "architect.list_agent_versions",
    "architect.list_created_workflows",
    "architect.list_workflow_versions",
    "architect.list_workflow_step_kinds",
    "architect.list_capabilities",
    "architect.get_capability",
    "architect.search_design_knowledge",
    "architect.save_agent",
    "architect.save_workflow",
    "architect.list_eval_suites",
    "architect.get_eval_run",
    "architect.list_mcp_catalog",
    "architect.list_mcp_servers",
    "architect.publish_agent",
    "architect.restore_agent_version",
    "architect.archive_agent",
    "architect.publish_workflow",
    "architect.restore_workflow_version",
    "architect.archive_workflow",
    "architect.set_workflow_schedule",
    "architect.create_eval_suite",
    "architect.add_eval_case",
    "architect.attach_scorer",
    "architect.start_eval_run",
    "architect.install_mcp_server",
    "architect.connect_mcp_server",
    "architect.set_mcp_server_state",
)
# The tools that go live: the seed lists them in the Architect's approvals.tools.
GATED_TOOL_IDS = ARCHITECT_GATED_TOOL_IDS
assert TOOL_IDS[-len(GATED_TOOL_IDS):] == GATED_TOOL_IDS
# `created_by` of a version made through a tool (the person who approved is in the approval record).
ARCHITECT_ACTOR = "architect"
EVAL_GATED_TOOL_IDS = (
    "architect.create_eval_suite",
    "architect.add_eval_case",
    "architect.attach_scorer",
    "architect.start_eval_run",
)
SCHEDULE_ACTIONS = ("create", "pause", "resume", "delete")

STEP_KINDS: list[dict[str, Any]] = [
    {
        "kind": "agent",
        "fields": {
            "id": "step id",
            "agent": "id of an agent from list_approved_tools.agents (it may still be a draft: the workflow saves, but "
            "publish_workflow needs a published version of every agent it names, error agent_not_published; call it with "
            "publish_agents true to publish the draft ones with it)",
            "prompt": "text with {{input}} / {{previous}} / {{steps.<id>}} placeholders (simple workflows), or",
            "input": "an object of values (see input_values); one string value becomes the agent's whole prompt",
            "next": "optional: a step id, or \"end\"; absent means the following step",
        },
        "description": "Run one agent and pass its answer on. Give exactly one of prompt and input. If the agent has "
        "an output_schema its answer is an object and a later step reads a field as steps.<id>.output.<field>.",
    },
    {
        "kind": "parallel",
        "fields": {"id": "step id", "branches": "2 to 4 steps that run together: an agent step (id, agent, and prompt "
                   "or input; kind may be left out), a tool, workflow or sleep step, or a todo kept from an import; "
                   "none has a next"},
        "description": "Run steps at the same time. The step after it starts when all have finished, "
        "so a parallel step cannot be last; that step reads each branch as {{steps.<branch id>}}.",
    },
    {
        "kind": "tool",
        "fields": {
            "id": "step id", "tool": "id of a tool from list_approved_tools.tools",
            "params": "object of the tool's arguments; values as in input_values",
            "next": "optional: a step id, or \"end\"; absent means the following step (workflow.return ends)",
            "on_error": "optional: \"fail\" (default: a tool error result fails the run) or \"continue\" (the error "
            "result is kept as the output and the run goes on; test it with a branch: exists steps.<id>.output.error)",
        },
        "description": "Call one approved tool (its arguments and an example are in list_approved_tools). The step's "
        "output is the tool's result: steps.<id>.output.<field>.",
    },
    {
        "kind": "workflow",
        "fields": {
            "id": "step id", "workflow": "id of a workflow from list_approved_tools.workflows (published ones)",
            "params": "object of that workflow's input, as its input_schema says; values as in input_values",
            "version": "optional: pin a published version; absent means the latest one when the run starts",
            "next": "optional: a step id, or \"end\"; absent means the following step",
            "on_error": "optional: \"fail\" (default) or \"continue\" (a failed or cancelled child is kept as the "
            "output {error: {code}} and the run goes on)",
            "timeout": "optional: how long to wait for the child, seconds or ISO 8601 up to \"P90D\" (or give "
            "deadline, a time with an offset); at it the child is cancelled",
            "on_timeout": "optional, with timeout or deadline: \"fail\" (default) or \"continue\", which needs "
            "timeout_next (a step id) and outputs {timed_out: true}",
        },
        "description": "Run another published workflow as a child run and wait for it. The step's output is the "
        "child run's output. It cannot run this workflow itself, directly or through another.",
    },
    {
        "kind": "sleep",
        "fields": {
            "id": "step id",
            "duration": "seconds or ISO 8601 (\"PT90M\", \"P3D\"), 1 s to 30 days; exactly one of duration and until",
            "until": "an ISO 8601 date and time with an offset (\"2026-12-01T09:00:00+08:00\"), at most 30 days ahead; "
            "a past time continues at once",
            "next": "optional: a step id, or \"end\"; absent means the following step",
        },
        "description": "Wait, then continue. The wait is durable (a restart waits only for the rest) and cancelling the "
        "run ends it. duration and until may be a placeholder, $ref or $template. Output: wake_at, woke_at. Use it for "
        "any wait over two minutes; clock.sleep only paces within a step.",
    },
    {
        "kind": "branch",
        "fields": {
            "id": "step id",
            "cases": "1 to 8 of {\"when\": <condition>, \"next\": <step id>}; the first whose condition holds is taken",
            "default": "step id taken when no case holds",
        },
        "description": "Go to one of several steps. A branch has no output and no next. Use it to end early: send the "
        "unwanted case to a workflow.return step, the rest to the following step.",
    },
    {
        "kind": "foreach",
        "fields": {
            "id": "step id",
            "items": "the list: a whole-value placeholder such as {{steps.<id>}}, or {\"$ref\": \"input.<field>\"}",
            "max_items": f"required, 1 to {MAX_LOOP_ITERATIONS}: a longer list fails the step",
            "concurrency": "optional, 1 (default) to 8 items at once",
            "on_item_error": "optional: \"fail\" (default) or \"collect\" (the error takes the item's place)",
            "body": "{\"steps\": [...], \"start\": optional}: agent, tool, workflow, branch, sleep and todo steps, and "
            "one level of nested foreach or loop; a body step reads the item as {\"$ref\": \"loop.<id>.item\"} and its "
            "index as loop.<id>.index",
            "next": "optional: a step id, or \"end\"; absent means the following step",
        },
        "description": "Run the body once per item. The output is the list of each item's last body output, in order; "
        "steps after the loop read steps.<id>.output, never a body step. No approval, input or parallel step in a body.",
    },
    {
        "kind": "loop",
        "fields": {
            "id": "step id",
            "while": "a condition checked before each round, or",
            "until": "a condition checked after each round; exactly one of while and until",
            "max_iterations": f"required, 1 to {MAX_LOOP_ITERATIONS}",
            "on_max_iterations": "optional: \"fail\" (default) or \"exit\"",
            "state": "optional: the first round's state, read in the body as loop.<id>.state.<field>",
            "carry": "optional: the next round's state, built from the body's outputs",
            "body": "as in foreach",
            "next": "optional: a step id, or \"end\"; absent means the following step",
        },
        "description": "Repeat the body. Output: iterations, exited, last, state.",
    },
    {
        "kind": "approval",
        "fields": {
            "id": "step id",
            "prompt": "what the person is asked to approve",
            "timeout": "seconds or ISO 8601 up to \"P90D\" (or give deadline, a time with an offset); exactly one",
            "on_timeout": "optional: \"fail\" (default), \"continue\" (needs timeout_next), \"approve\" or \"reject\"; "
            "choose approve only when the person asked for that",
            "next": "optional: a step id, or \"end\"; absent means the following step",
        },
        "description": "Wait for a person's approval; a rejection ends the run. {{previous}} stays the answer before it.",
    },
    {
        "kind": "input",
        "fields": {
            "id": "step id",
            "prompt": "what the person is asked for",
            "resume_schema": "a JSON Schema object the submitted data must fit",
            "timeout": "seconds or ISO 8601 up to \"P90D\" (or give deadline); exactly one",
            "on_timeout": "optional: \"fail\" (default), \"continue\" (needs timeout_next) or \"default\" (needs "
            "default_data)",
            "next": "optional: a step id, or \"end\"; absent means the following step",
        },
        "description": "Wait for a person's data. Output: steps.<id>.output.data.<field>.",
    },
    {
        "kind": "todo",
        "fields": {
            "id": "step id", "source_node_type": "the node type of the imported file", "reason": "a fixed code",
            "next": "optional: a step id, or \"end\"; absent means the following step",
        },
        "description": "An unfinished part of an imported workflow. Never write a new one: keep it exactly as it is, or "
        "replace it with real steps. The draft saves; publishing is refused while one remains.",
    },
]
PLACEHOLDERS = {
    "{{input}}": "the text the workflow was started with (only when the workflow has no input_schema)",
    "{{previous}}": "the answer of the step before this one (not after a parallel step or a branch)",
    "{{steps.<id>}}": "the answer of an earlier step, or of a branch of an earlier parallel step",
}
LIMITS = {
    "steps": f"1 to {MAX_STEPS} (parallel branches and loop body steps count); they run in list order unless a step has "
    "next or a branch chooses",
    "branches": "2 to 4 per parallel step",
    "loops": "foreach and loop steps nest at most two deep; no loop, approval or input step inside a parallel branch or "
    "a loop body except a nested loop",
    "code": "code and evaluate steps are not supported; conditions are branch steps and loop conditions",
    "max_run_duration": "optional, beside steps: how long one run may live (seconds or ISO 8601, at most \"P365D\"). "
    "Without it a run gets the platform's default plus its longest single wait; no step or wait outlives it",
}
INPUT_VALUES = {
    "where": "an agent step's input, a tool step's params, and every value inside them",
    "literal": "any JSON value is passed as it is: 24, true, [\"zh-Hant\"], {\"method\": \"GET\"}",
    "ref": "{\"$ref\": \"steps.feed.output.text\"} passes the referenced value with its type; paths are "
    "input.<field>, steps.<id>.output[.<field>|.<list index>...]. A $ref is allowed only as a whole value (a param or "
    "input field) or at any depth inside a nested object or list; a marker is an object with exactly one key, so "
    "$ref and $template never take sibling keys (a half-marker is refused at publish)",
    "template": "{\"$template\": <json>} is a literal whose strings may hold {{ steps.<id>.output.<field> }} "
    "placeholders; a string that is exactly one placeholder keeps the value's type (an array stays an array), a string "
    "with other text around it concatenates strings, numbers and booleans (\"Bearer {{ steps.session.output.json.token }}\"). "
    "Keys are never templated. Example for an agent: {\"prompt\": {\"$template\": \"Task: summarise\\n{{ steps.pick.output.title }}\"}}",
    "legacy": "in a workflow without input_schema a string param that is exactly {{input}}, {{previous}} or "
    "{{steps.<id>}} is also accepted",
    "workflow_input": "give the workflow an input_schema (an object schema with required fields; there are no input "
    "defaults, so a run must pass every required field) and read a field as input.<field>",
}
CONDITIONS = {
    "form": "{\"op\": \"eq|ne|gt|lt|contains|exists\", \"left\": <$ref or literal>, \"right\": <$ref or literal>}; "
    "exists takes only left; combine with {\"all\": [...]}, {\"any\": [...]}, {\"not\": <condition>}",
    "example": {
        "id": "gate", "kind": "branch",
        "cases": [{"when": {"op": "eq", "left": {"$ref": "steps.fetch.output.ok"}, "right": True}, "next": "parse"}],
        "default": "failed",
    },
    "note": "a non-2xx http.request answer is a result ({status, ok, ...}), not an error: gate on steps.<id>.output.ok",
    "exists": "exists is true when the path exists and is not null (a missing path and a JSON null are both false); "
    "it takes only left",
    "ne": "ne compares values: it is true when the two values differ, and null is an ordinary value (ne against null is "
    "true for any non-null value, false for null). A path that does not exist makes the comparison unknown, and an "
    "unknown comparison is not satisfied, so the case is skipped (the same holds for eq, gt, lt and contains). "
    "To accept both a null and a missing value test exists, not ne",
    "other_ops": "gt and lt compare two numbers or two strings, otherwise false; contains is a substring of a string, "
    "an element of a list or a key of an object",
}
STEP_OUTPUT = {
    "tool": "a tool step's output is the tool's result, exactly as list_approved_tools shows in result_example: "
    "reference it as steps.<id>.output, or a path into it such as steps.<id>.output.ok or steps.<id>.output.items.0.title; "
    "clock.now returns a bare string unless `parts: true`, which returns {iso, date, hour, minute, hour_prefix, weekday, epoch_s}; "
    "`offset_minutes` shifts the time, e.g. -60 for one hour ago",
    "agent": "an agent step's output is its answer (text), or an object when the agent has an output_schema",
    "approvals": "approvals gate agent-initiated calls only: an agent granted http.request waits for a person on each "
    "call, but a workflow tool step runs as published, with no approval each run (the person reviewed the workflow "
    "when publishing it); list_approved_tools says so in each tool's approval",
}
AGENT_OUTPUT = {
    "how": "save_agent with output_schema (a JSON Schema object, for example {\"type\": \"object\", \"properties\": "
    "{\"picks\": {\"type\": \"array\", \"items\": {\"type\": \"string\"}, \"maxItems\": 3}}, \"required\": "
    "[\"picks\"], \"additionalProperties\": false}); every answer then matches it",
    "reading": "a later step reads steps.<agent step id>.output.picks, or .picks.0 for the first element",
    "one_agent_per_shape": "the schema belongs to the agent, so two steps that need different answer shapes need two agents",
    "output_mode": {
        "tool": "the default: the model gives the object by calling the output tool",
        "native": "the provider's JSON-schema response format: needs a model with JSON-schema output, or the run ends "
        "output_mode_unsupported",
        "prompted": "the model is told the schema and writes the JSON as its text answer",
        "saving": "leave output_mode out to keep what the draft has; \"tool\" goes back to the default",
    },
    "output_invalid": "read the attempts with control__run_events (without failures_only; for an agent step, on its "
    "child_run_id). Attempts that wrote the JSON as a model_message's text, not through the output tool: save_agent "
    "with the whole definition (control__agent_get) and output_mode \"prompted\", then publish_agent (a card). If the "
    "JSON itself breaks the schema, the mode is not the cause: fix the schema or the instructions",
}
RESULTS_AND_ERRORS = {
    "tool_error": "a tool that returns {error: {code, message}} fails the run with that code (for example "
    "http_timeout, feed_invalid, expression_invalid). An http.request write (any method but GET) that was sent and "
    "got no complete answer returns no error: the run ends needs_attention, which on_error continue does not keep, and so "
    "does a workflow or agent run that called it and waits for it",
    "workflow.return": "workflow.return {value} returns its value unchanged and, as the last step of a path, ends the run "
    "with it as the run's output; give it a value {error: {code: \"my_code\", message: ...}} to end the run failed "
    "with that stable code, or a shaped result such as {ended: \"nothing new\"} to end it normally. End a "
    "\"nothing to do\" exit (outside a time slot, already posted, nothing new) with outcome \"skipped\": "
    "workflow.return {value: {status: \"outside_slot\"}, outcome: \"skipped\"} ends the run `skipped`, not completed",
    "output_schema": "the workflow's optional output_schema describes the shapes the run may end with",
}
CONNECTIONS = (
    "An http.request step or agent call may name a connection (control__settings_connection_list) instead of carrying "
    "a credential: {\"connection\": \"crm\", \"method\": \"GET\", \"path\": \"/v1/items\"}, or with a full "
    "`url` on one of the connection's hosts (a next page). `connection` is a literal name in a step; an agent lists it "
    "in `connections`. Without a connection for the service, ask the person to add one under Settings -> Connections"
)
PATTERN = (
    "A common shape: collect with http.request (gate on .ok) -> shape with feed.parse / json.query / html.extract -> agent steps that "
    "pick and write -> text.check -> gate with branch -> post with http.request. Give the workflow a boolean input such "
    "as dry that stops before the posting step (a branch to a workflow.return step), and offer a dry run first."
)


def error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, **extra}}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _code(exc: ValueError) -> tuple[str, str]:
    """`code` and message of a compile ValueError that starts "code: ..."; other errors are invalid_spec."""
    message = str(exc)
    head, sep, _ = message.partition(":")
    if sep and re.fullmatch(r"[a-z_]+", head):
        return head, message
    return "invalid_spec", message


_SpecT = TypeVar("_SpecT", bound=BaseModel)


def coerce_spec(model: type[_SpecT], value: Any) -> tuple[_SpecT | None, dict[str, Any] | None]:
    """The spec as `model`: an instance, a dict, or a string that parses as a JSON object (thinking models
    sometimes JSON-encode the argument). Anything else is the usual `invalid_spec` error object, never a
    raw validation error, so the model reads one plain message."""
    if isinstance(value, model):
        return value, None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None, error("invalid_spec", "spec must be a JSON object (the definition itself), not text.")
    if not isinstance(value, dict):
        return None, error("invalid_spec", "spec must be a JSON object (the definition itself).")
    try:
        return model.model_validate(value), None
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'spec'}: {e['msg']}" for e in exc.errors()[:6]
        )
        return None, error("invalid_spec", problems)


def _marked(created_via: str | None) -> bool:
    return bool(created_via) and created_via.startswith(ARCHITECT_MARKER_PREFIX)


class _Kind:
    """The statements of one definition kind (agents or workflows), built on its tables."""

    def __init__(self, label: str) -> None:
        self.label = label
        tables = BY_KIND[label]
        self.definitions, self._versions = tables.definitions, tables.versions
        self._owner = tables.versions.c[tables.owner]

    def _rows(self, tenant_id: str, *conditions: Any) -> Select:
        d = self.definitions
        builtin = d.c.builtin if "builtin" in d.c else false()
        return select(
            d.c.id, d.c.slug, d.c.name, d.c.draft_spec, d.c.archived, d.c.revision, builtin.label("builtin")
        ).where(d.c.tenant_id == tenant_id, *conditions)

    def by_slug(self, tenant_id: str, slug: str) -> Select:
        return self._rows(tenant_id, self.definitions.c.slug == slug)

    def by_id(self, tenant_id: str, row_id: str) -> Select:
        """A reference may also be the row's UUID (`uuid` in the listings): only a definition with a slug is the
        Architect's, the same rule as by slug."""
        d = self.definitions
        return self._rows(tenant_id, d.c.id == row_id, d.c.slug.is_not(None))

    def _of(self, tenant_id: str, row_id: str, *columns: str) -> Select:
        """`columns` of the definition's versions, newest first."""
        v = self._versions
        return (
            select(*(v.c[name] for name in columns))
            .where(self._owner == row_id, v.c.tenant_id == tenant_id)
            .order_by(v.c.version.desc())
        )

    def latest(self, tenant_id: str, row_id: str) -> Select:
        return self._of(tenant_id, row_id, "version", "created_via", "spec").limit(1)

    def history(self, tenant_id: str, row_id: str) -> Select:
        return self._of(tenant_id, row_id, "version", "created_via", "created_at")

    def listing(self, tenant_id: str) -> Select:
        d = self.definitions
        conditions = [d.c.tenant_id == tenant_id, d.c.slug.is_not(None), not_(d.c.archived)]
        if "builtin" in d.c:
            conditions.append(not_(d.c.builtin))
        return select(d.c.id, d.c.slug, d.c.name, d.c.draft_spec).where(*conditions).order_by(d.c.slug)

    def insert(
        self, tenant_id: str, row_id: str, slug: str, name: str, spec: dict[str, Any], now: datetime
    ) -> Insert:
        d = self.definitions
        values: dict[str, Any] = {
            "id": row_id, "tenant_id": tenant_id, "name": name, "draft_spec": spec, "archived": False,
            "slug": slug, "created_at": now, "updated_at": now,
        }
        if "builtin" in d.c:
            values["builtin"] = False
        return sql_insert(d).values(values)

    def update(
        self, tenant_id: str, row_id: str, name: str, spec: dict[str, Any], now: datetime, expected: int
    ) -> Update:
        """The guarded UPDATE of the draft; returns the new revision, or no row when it moved on."""
        d = self.definitions
        return (
            sql_update(d).where(d.c.id == row_id, d.c.tenant_id == tenant_id, d.c.revision == expected)
            .values(name=name, draft_spec=spec, updated_at=now, revision=d.c.revision + 1)
            .returning(d.c.revision)
        )

    def revision(self, tenant_id: str, row_id: str) -> Select:
        d = self.definitions
        return select(d.c.revision).where(d.c.id == row_id, d.c.tenant_id == tenant_id)


AGENTS = _Kind("agent")
WORKFLOWS = _Kind("workflow")
_VERSION_SPEC = text("SELECT spec FROM workflow_versions WHERE workflow_id = :w AND tenant_id = :t AND version = :v")


def _fetch(conn: Connection, kind: _Kind, tenant_id: str, ref: str) -> Any:
    """The Architect's definition named by `ref`, a slug or a UUID (the row's `uuid`); None when there is none."""
    as_id = as_uuid(ref)
    statement = kind.by_id(tenant_id, as_id) if as_id is not None else kind.by_slug(tenant_id, ref)
    return conn.execute(statement).mappings().first()


def _list_created(engine: Engine, tenant_id: str, kind: _Kind) -> list[dict[str, Any]]:
    out = []
    with engine.connect() as conn:
        for row in conn.execute(kind.listing(tenant_id)).mappings().all():
            history = conn.execute(kind.history(tenant_id, row["id"])).mappings().all()
            latest = conn.execute(kind.latest(tenant_id, row["id"])).mappings().first()
            draft = row["draft_spec"] or {}
            out.append({
                **{k: draft[k] for k in ARCHITECT_STATED_SECTIONS if k in draft},  # an agent's `bot`, `supervision`
                **({"output_mode": mode} if (mode := (draft.get("output") or {}).get("mode")) else {}),
                "id": row["slug"],
                "uuid": str(row["id"]),
                "name": row["name"],
                "versions": len(history),
                "latest_created_via": history[0]["created_via"] if history else None,
                "draft": latest is None or row["draft_spec"] != latest["spec"],
                # What is live: the published version (null = never published, so only a draft exists) and whether
                # the draft has changes the published version does not. Archived definitions are left out of this
                # listing, so `archived` is always false here (platform.list_workflows / list_agents show them).
                "published_version": latest["version"] if latest is not None else None,
                "draft_pending": latest is not None and row["draft_spec"] != latest["spec"],
                "archived": False,
            })
    return out


def _list_versions(engine: Engine, tenant_id: str, kind: _Kind, slug: str) -> dict[str, Any]:
    with engine.connect() as conn:
        row = _fetch(conn, kind, tenant_id, slug)
        if row is None or row["builtin"]:
            return error("not_found", f"No definition made by the Architect has the id {slug!r}.")
        history = conn.execute(kind.history(tenant_id, row["id"])).mappings().all()
    return {
        "id": row["slug"],
        "uuid": str(row["id"]),
        "name": row["name"],
        "versions": [
            {"version": h["version"], "created_via": h["created_via"], "created_at": h["created_at"].isoformat()}
            for h in history
        ],
    }


# `(row being replaced or None, compiled spec)`; raises ValueError(`code: message`) to refuse the write.
AgentGuard = Callable[[Any, dict[str, Any]], None]


def _save(
    engine: Engine, tenant_id: str, kind: _Kind, *, slug: str | None, derived_from: str, name: str,
    build: Callable[[dict[str, Any] | None], dict[str, Any]], confirm: bool,
    before_write: Callable[[int], None] | None = None, may_write: AgentGuard | None = None,
    wrote: list[tuple[str, bool]] | None = None,
) -> dict[str, Any]:
    """Write the draft of one definition (blocking). `slug` None derives one from the name. `build` makes the spec
    to write from the row's draft (None: a new row); its ValueError is the tool error of its code. `wrote` collects
    `(row id, whether it is new)` of the row written, once committed.

    Optimistic concurrency (eap_run_store.revisions): the write is guarded by the revision this call read, so
    a person or another run that saved the same draft in between is never silently overwritten. On a
    conflict the whole call runs once more against the fresh row (every check is re-made, then the same
    change is applied on it); a second conflict is the tool error `revision_mismatch` with the current
    revision, which the model reads and decides on. `before_write(attempt)` is a test seam."""
    mismatch: RevisionMismatch | None = None
    for attempt in (1, 2):
        try:
            return _save_once(
                engine, tenant_id, kind, slug=slug, derived_from=derived_from, name=name, build=build,
                confirm=confirm, before_write=(lambda: before_write(attempt)) if before_write else None,
                may_write=may_write, wrote=wrote,
            )
        except RevisionMismatch as exc:
            mismatch = exc
        except ValueError as exc:  # raised before anything was written: the transaction rolls back
            code, message = _code(exc)
            return error(code, message)
    assert mismatch is not None
    label = "agent" if kind is AGENTS else "workflow"
    return error(
        "revision_mismatch",
        f"The {label} was changed by someone else while this save ran (now at revision {mismatch.current_revision}) "
        "and again on the retry. Read it again before saving, so their change is not lost.",
        current_revision=mismatch.current_revision,
    )


def _save_once(
    engine: Engine, tenant_id: str, kind: _Kind, *, slug: str | None, derived_from: str, name: str,
    build: Callable[[dict[str, Any] | None], dict[str, Any]], confirm: bool,
    before_write: Callable[[], None] | None, may_write: AgentGuard | None, wrote: list[tuple[str, bool]] | None,
) -> dict[str, Any]:
    label = "agent" if kind is AGENTS else "workflow"
    with engine.begin() as conn:
        row = None
        if slug is not None and as_uuid(slug) is not None:
            # The UUID of an existing definition: update that one (its slug stays), never create from a UUID.
            row = _fetch(conn, kind, tenant_id, slug)
            if row is None:
                return error("not_found", f"No {label} made by the Architect has the uuid {slug!r}.")
            slug = row["slug"]
        elif slug is not None:
            if slug in RESERVED_AGENT_IDS:
                return error("reserved_id", f"{slug!r} is a built-in {label} id; choose another id.")
            row = conn.execute(kind.by_slug(tenant_id, slug)).mappings().first()
        else:
            base = slugify(derived_from, kind.label)
            for n in range(1, 50):
                candidate = base if n == 1 else f"{base[:44]}-{n}"
                if candidate in RESERVED_AGENT_IDS:
                    continue
                found = conn.execute(kind.by_slug(tenant_id, candidate)).mappings().first()
                if found is None:
                    slug = candidate
                    break
                if found["name"] == name and not found["builtin"] and found["draft_spec"] == build(None):
                    slug, row = candidate, found  # the same draft again: a retried call
                    break
            if slug is None:
                return error("id_conflict", "Could not find a free id; give the definition an id.")
        if row is not None:
            if row["builtin"]:
                return error("builtin_agent", f"{slug!r} is a built-in agent; the Architect does not edit it.")
            if row["archived"]:
                return error("archived", f"The {label} {slug!r} is archived; it cannot be edited.")
            if may_write is not None:  # before the confirmation: what this run may not write, it never asks about
                may_write(row, build(row["draft_spec"]))
            latest = conn.execute(kind.latest(tenant_id, row["id"])).mappings().first()
            if latest is not None and not _marked(latest["created_via"]) and not confirm:
                return {
                    "status": "needs_confirmation",
                    "reason": "edited_by_hand",
                    "id": slug,
                    "message": f"The latest version of {slug!r} (v{latest['version']}) was made or edited by hand. "
                    "Tell the person, and call this tool again with confirm: true only after they say yes.",
                }
            spec_json = build(row["draft_spec"])
            if before_write is not None:
                before_write()
            written = conn.execute(
                kind.update(tenant_id, row["id"], name, spec_json, _now(), row["revision"])
            ).scalar_one_or_none()
            if written is None:  # the row moved on since this call read it (or is gone)
                current = conn.execute(kind.revision(tenant_id, row["id"])).scalar_one_or_none()
                if current is None:
                    return error("not_found", f"The {label} {slug!r} was deleted while this save ran.")
                raise RevisionMismatch(int(current), int(row["revision"]))
            revision = int(written)
            target = (str(row["id"]), False)
        else:
            spec_json = build(None)
            if may_write is not None:
                may_write(None, spec_json)
            target = (str(uuid.uuid4()), True)
            try:
                with conn.begin_nested():
                    conn.execute(kind.insert(tenant_id, target[0], slug, name, spec_json, _now()))
            except IntegrityError:
                return error("id_conflict", f"The id {slug!r} was taken a moment ago; call again.")
            revision = 1
    if wrote is not None:  # after the commit
        wrote.append(target)
    return {"id": slug, "version": None, "status": "draft", "revision": revision}


async def list_approved_tools(engine: Engine, tenant_id: str) -> dict[str, Any]:
    # `integration` is for people's pickers only (ToolDeclaration.integration): the model is not sent it.
    return (await approved_for_tenant(engine, tenant_id)).model_dump(
        mode="json", exclude={"tools": {"__all__": {"integration"}}}
    )


async def list_created_agents(engine: Engine, tenant_id: str) -> dict[str, Any]:
    return {"agents": await asyncio.to_thread(_list_created, engine, tenant_id, AGENTS)}


async def list_agent_versions(engine: Engine, tenant_id: str, id: str) -> dict[str, Any]:
    return await asyncio.to_thread(_list_versions, engine, tenant_id, AGENTS, id)


async def list_created_workflows(engine: Engine, tenant_id: str) -> dict[str, Any]:
    return {"workflows": await asyncio.to_thread(_list_created, engine, tenant_id, WORKFLOWS)}


async def list_workflow_versions(engine: Engine, tenant_id: str, id: str) -> dict[str, Any]:
    return await asyncio.to_thread(_list_versions, engine, tenant_id, WORKFLOWS, id)


async def list_workflow_step_kinds() -> dict[str, Any]:
    return {
        "step_kinds": STEP_KINDS, "placeholders": PLACEHOLDERS, "limits": LIMITS, "input_values": INPUT_VALUES,
        "conditions": CONDITIONS, "step_output": STEP_OUTPUT, "agent_output": AGENT_OUTPUT, "results_and_errors": RESULTS_AND_ERRORS,
        "pattern": PATTERN, "connections": CONNECTIONS,
    }


async def record_provenance(
    tenant_id: str, run_id: str | None, kind: str, definition_id: str, card: str = "draft", version: int | None = None
) -> None:
    """Ask the control plane to record what this run based a draft (or a publish card) on. Best effort: the
    hashes, the principal and the tool-call names are derived on the API side from the run's own events, so
    nothing here can add tenant text or a secret, and a failure never fails the save."""
    if not run_id:
        return
    from eap_worker import control_bridge

    args: dict[str, Any] = {"kind": kind, "definition_id": definition_id, "card": card}
    if version is not None:
        args["version"] = version
    answer = await control_bridge.call_control(tenant_id, run_id, "provenance.record", args)
    if "error" in answer:
        log.warning("architect provenance not recorded run=%s id=%s code=%s", run_id, definition_id, answer["error"].get("code"))


def _setting_fix(name: str) -> str:
    """How the Architect removes a model setting a model refuses: by saving without it when its format states it."""
    if name in ArchitectModelSettings.model_fields:
        return f"call save_agent again without model_settings.{name}, or choose a model that accepts it."
    return (
        f"the Architect's format has no {name} setting, so a save keeps it: ask the person to remove {name} in the "
        "agent editor, or choose a model that accepts it."
    )


def _problem_fix(problem: PublishProblem) -> str:
    if problem.setting is not None:
        return _setting_fix(problem.setting)
    return "change the draft so that this no longer holds and save it again, before you ask to publish."


def _publish_refusal_warnings(engine: Engine, tenant_id: str, slug: str, spec: AgentSpec) -> list[str]:
    """What publishing the draft just saved would be refused for, as save warnings (a draft is saved anyway)."""

    def dry(conn: Connection) -> list[str]:
        row, err = _resolve(conn, AGENTS, tenant_id, slug)
        if err is not None:
            return []
        found = publish_problems(conn, tenant_id, spec, agent_id=str(row["id"]))
        return [p.warning(_problem_fix(p)) for p in found]

    try:
        return _dry_run(engine, dry)
    except Exception:  # noqa: BLE001 - the draft is saved; a warning is advice
        log.warning("architect.save_agent publish check failed tenant=%s id=%s", tenant_id, slug, exc_info=True)
        return []


async def _secret_warnings(engine: Engine, tenant_id: str, agent_id: str, spec: AgentSpec) -> list[str]:
    """What the draft just saved says badly about secrets, as save warnings (names only). Advice: whatever fails here
    never fails the save."""
    try:
        granted: set[str] | None = None
        if enforcement_requested() and supports_grants(policy_engine()):
            subject = ResourceRef("agent", agent_id, tenant_id)
            granted = set(await policy_engine().used_by(subject, "secret"))

        def read() -> list[dict[str, str]]:
            with engine.connect() as conn:
                return agent_secret_warnings(conn, tenant_id, spec.model_dump(mode="json"), granted)

        return [w["message"] for w in await asyncio.to_thread(read)]
    except Exception as exc:  # noqa: BLE001
        log.warning("architect.save_agent secret check failed tenant=%s code=%s", tenant_id, type(exc).__name__)
        return []


async def _link_saved(
    engine: Engine, tenant_id: str, run_id: str | None, kind: str, wrote: list[tuple[str, bool]]
) -> None:
    """The row a save wrote is linked in the policy engine before the tool returns; a new one gets its owner."""
    row_id, new = wrote[-1]
    await link_created(engine, tenant_id, run_id, kind, row_id, new=new)


async def _link_schedule(engine: Engine, tenant_id: str, run_id: str | None, result: dict[str, Any]) -> None:
    if result.get("status") == "created":
        await link_created(engine, tenant_id, run_id, "schedule", result["schedule_id"])


async def save_agent(
    engine: Engine, tenant_id: str, spec: ArchitectAgentSpec | dict[str, Any] | str, confirm: bool = False,
    *, allowlist: Allowlist | None = None, run_id: str | None = None, may_write: AgentGuard | None = None,
) -> dict[str, Any]:
    """`may_write(row, compiled)` refuses a write with a ValueError(`code: message`); `row` None for a new agent."""
    spec, problem = coerce_spec(ArchitectAgentSpec, spec)
    if problem is not None:
        return problem
    allowlist = allowlist or await approved_for_tenant(engine, tenant_id)
    written: list[AgentSpec] = []  # what the last `build` made: the spec the save wrote

    def build(draft: dict[str, Any] | None) -> dict[str, Any]:
        written.append(compile_agent(spec, allowlist, draft))
        return written[-1].model_dump(mode="json")

    wrote: list[tuple[str, bool]] = []
    result = await asyncio.to_thread(
        _save, engine, tenant_id, AGENTS, slug=None if is_generic_id(spec.id) else spec.id, derived_from=spec.name,
        name=spec.name, build=build, confirm=confirm, may_write=may_write, wrote=wrote,
    )
    if "error" in result or result.get("status") != "draft":
        return result
    await _link_saved(engine, tenant_id, run_id, "agent", wrote)
    compiled = written[-1]
    warnings = await asyncio.to_thread(_publish_refusal_warnings, engine, tenant_id, result["id"], compiled)
    warnings += [f"{name!r} is a reserved platform tool name" for name in reserved_tool_name_conflicts(compiled)]
    warnings += await _secret_warnings(engine, tenant_id, wrote[-1][0], compiled)
    if compiled.approvals is not None:
        warnings.append("A person approves each call of: " + ", ".join(compiled.approvals.tools))
    log.info("architect.save_agent tenant=%s run=%s id=%s", tenant_id, run_id, result["id"])
    await record_provenance(tenant_id, run_id, "agent", result["id"])
    return {**result, "warnings": warnings}


async def save_workflow(
    engine: Engine, tenant_id: str, spec: ArchitectWorkflowSpec | dict[str, Any] | str, confirm: bool = False,
    *, allowlist: Allowlist | None = None, run_id: str | None = None,
    guard: Callable[[dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """`guard(compiled, draft)` answers the spec to write, or refuses with a ValueError(`code: message`)."""
    spec, problem = coerce_spec(ArchitectWorkflowSpec, spec)
    if problem is not None:
        return problem
    allowlist = allowlist or await approved_for_tenant(engine, tenant_id)
    try:
        compiled = compile_workflow(spec, allowlist)
    except ValueError as exc:
        code, message = _code(exc)
        return error(code, message)
    spec_json = compiled.model_dump(mode="json")

    def build(draft: dict[str, Any] | None) -> dict[str, Any]:
        written = added_todos(spec_json, draft)
        if written:
            raise ValueError(
                f"todo_not_writable: {', '.join(written)} (a todo step marks an unfinished part of an imported "
                "workflow: keep one exactly as it is or replace it with real steps)")
        return spec_json if guard is None else guard(spec_json, draft)

    wrote: list[tuple[str, bool]] = []
    result = await asyncio.to_thread(
        _save, engine, tenant_id, WORKFLOWS, slug=None if is_generic_id(spec.id) else spec.id, derived_from=spec.name,
        name=compiled.name, build=build, confirm=confirm, wrote=wrote,
    )
    if "error" in result or result.get("status") != "draft":
        return result
    await _link_saved(engine, tenant_id, run_id, "workflow", wrote)
    log.info("architect.save_workflow tenant=%s run=%s id=%s", tenant_id, run_id, result["id"])
    await record_provenance(tenant_id, run_id, "workflow", result["id"])
    return {**result, "warnings": []}


# ----------------------------------------------------------------------------------- gated tools

T = TypeVar("T")
_REFUSAL_CODES = {400: "no_draft", 404: "not_found", 409: "conflict", 422: "publish_refused", 503: "unavailable"}


def _via(run_id: str | None) -> str:
    return f"{ARCHITECT_MARKER_PREFIX}:{run_id}" if run_id else ARCHITECT_MARKER_PREFIX


def _refusal(exc: DefinitionError) -> dict[str, Any]:
    """A refusal of a shared definition operation as the model reads it: `{error: {code, message, ...}}`."""
    return error(exc.code or _REFUSAL_CODES.get(exc.status_code, "refused"), exc.detail, **exc.extra)


def _resolve(conn: Connection, kind: _Kind, tenant_id: str, slug: str) -> tuple[Any, dict[str, Any] | None]:
    """The Architect's definition by slug, or an error: a built-in agent, a definition without a slug
    (someone else's: not reachable by slug) and another tenant's all refuse."""
    row = _fetch(conn, kind, tenant_id, slug)
    label = "agent" if kind is AGENTS else "workflow"
    if row is None:
        return None, error("not_found", f"No {label} made by the Architect has the id {slug!r}.")
    if row["builtin"]:
        return None, error("builtin_agent", f"{slug!r} is a built-in agent; the Architect does not change it.")
    return row, None


def _apply(
    engine: Engine, kind: _Kind, tenant_id: str, slug: str, op: Callable[[Connection, Any], dict[str, Any]]
) -> dict[str, Any]:
    """Run `op(conn, row)` on the Architect's definition `slug` in ONE transaction: committed when it
    returns, rolled back (the definition untouched) when it raises a DefinitionError, which becomes an
    error result."""
    try:
        with engine.begin() as conn:
            row, err = _resolve(conn, kind, tenant_id, slug)
            if err is not None:
                return err
            return op(conn, row)
    except DefinitionError as exc:
        return _refusal(exc)


def _published(slug: str, result: definitions.Published) -> dict[str, Any]:
    return {
        "id": slug,
        "version": result.version["version"],
        "status": "published",
        "warnings": [w["message"] for w in result.warnings],
    }


def publish_agent_sync(
    engine: Engine, tenant_id: str, id: str, run_id: str | None = None, approved_drafts: dict[str, str] | None = None
) -> dict[str, Any]:
    """Publish the agent's draft. `approved_drafts`: the drafts the approval card showed (its `binding`); another
    draft is refused with `changed_since_approval` and nothing is published. None: no card to hold it to."""
    tool_calling = tool_calling_reports()  # before the transaction: no provider is asked while a row is locked

    def op(conn: Connection, row: Any) -> dict[str, Any]:
        result = definitions.publish_agent(
            conn, tenant_id, str(row["id"]), created_by=ARCHITECT_ACTOR, created_via=_via(run_id),
            tool_calling=tool_calling, expected_drafts=approved_drafts,
        )
        return _published(id, result)

    return _apply(engine, AGENTS, tenant_id, id, op)


def restore_agent_version_sync(
    engine: Engine, tenant_id: str, id: str, version: int, discard_draft: bool = False, run_id: str | None = None
) -> dict[str, Any]:
    tool_calling = tool_calling_reports()

    def op(conn: Connection, row: Any) -> dict[str, Any]:
        result = definitions.restore_agent_version(
            conn, tenant_id, str(row["id"]), version, created_by=ARCHITECT_ACTOR, created_via=_via(run_id),
            discard_draft=discard_draft, tool_calling=tool_calling,
        )
        return {**_published(id, result), "status": "restored", "restored_from": version}

    return _apply(engine, AGENTS, tenant_id, id, op)


def archive_agent_sync(engine: Engine, tenant_id: str, id: str, run_id: str | None = None) -> dict[str, Any]:
    def op(conn: Connection, row: Any) -> dict[str, Any]:
        result = definitions.set_agent_archived(conn, tenant_id, str(row["id"]), True)
        return {"id": id, "status": "archived", "archived": result.archived}

    return _apply(engine, AGENTS, tenant_id, id, op)


def _agent_publisher(
    tenant_id: str, tool_calling: Any, slugs: dict[str, str]
) -> definitions.AgentPublisher:
    """The agent publish of `publish_workflow(publish_agents=True)`: `publish_agent`'s, for the Architect's own
    agents only. Records each published agent's slug in `slugs`."""

    def publish(conn: Connection, agent_id: str, created_via: str) -> definitions.Published:
        row = conn.execute(AGENTS.by_id(tenant_id, agent_id)).mappings().first()
        if row is None or row["builtin"]:
            raise DefinitionConflict(
                "the Architect did not make it, so it does not publish it; publish it from its page in Studio",
                code="not_the_architects",
            )
        slugs[agent_id] = row["slug"]
        return definitions.publish_agent(
            conn, tenant_id, agent_id, created_by=ARCHITECT_ACTOR, created_via=created_via, tool_calling=tool_calling,
        )

    return publish


def _workflow_listings(engine: Engine, tenant_id: str, slug: Any, version: int | None = None) -> McpListings:
    """What the MCP servers of the draft's (or version `version`'s) `mcp_tool` steps list now, for a publish or a
    restore. Blocking, and called before their transaction: no server is asked while a row is locked. A definition
    that is not there or does not validate lists nothing (the publish itself says what is wrong)."""
    if not isinstance(slug, str):
        return {}
    with engine.connect() as conn:
        row, err = _resolve(conn, WORKFLOWS, tenant_id, slug)
        if err is not None:
            return {}
        spec = row["draft_spec"] if version is None else conn.execute(
            _VERSION_SPEC, {"w": row["id"], "t": tenant_id, "v": version}).scalar_one_or_none()
    try:
        model = WorkflowSpec.model_validate(spec)
    except ValidationError:
        return {}
    return mcp_listings(engine, tenant_id, model)


def publish_workflow_sync(
    engine: Engine, tenant_id: str, id: str, run_id: str | None = None, publish_agents: bool = False,
    approved_drafts: dict[str, str] | None = None, originals_allowed: Collection[str] = (),
) -> dict[str, Any]:
    """Publish the workflow's draft (with `publish_agents`, the agent drafts it runs). `approved_drafts`: as
    `publish_agent_sync`, for the workflow and every agent draft published with it."""
    tool_calling = tool_calling_reports() if publish_agents else None  # before the transaction
    listings = _workflow_listings(engine, tenant_id, id)
    slugs: dict[str, str] = {}

    def op(conn: Connection, row: Any) -> dict[str, Any]:
        result = definitions.publish_workflow(
            conn, tenant_id, str(row["id"]), created_by=ARCHITECT_ACTOR, created_via=_via(run_id),
            publish_agent=_agent_publisher(tenant_id, tool_calling, slugs) if publish_agents else None,
            mcp_listings=listings, expected_drafts=approved_drafts, originals_allowed=originals_allowed,
        )
        published = _published(id, result)
        if publish_agents:
            published["published_agents"] = [
                {"id": slugs[a["agent_id"]], "name": a["name"], "version": a["version"]} for a in result.published_agents
            ]
            published["unpublished_agent_drafts"] = [
                {"id": a["slug"], "name": a["name"], "published_version": a["published_version"]}
                for a in result.agent_drafts
            ]
        return published

    answer = _apply(engine, WORKFLOWS, tenant_id, id, op)
    if not publish_agents and answer.get("error", {}).get("code") == "agent_not_published":
        answer["error"]["message"] += " (call publish_workflow with publish_agents true to publish them with it)"
    return answer


def restore_workflow_version_sync(
    engine: Engine, tenant_id: str, id: str, version: int, discard_draft: bool = False, run_id: str | None = None,
    originals_allowed: Collection[str] = (),
) -> dict[str, Any]:
    listings = _workflow_listings(engine, tenant_id, id, version)

    def op(conn: Connection, row: Any) -> dict[str, Any]:
        result = definitions.restore_workflow_version(
            conn, tenant_id, str(row["id"]), version, created_by=ARCHITECT_ACTOR, created_via=_via(run_id),
            discard_draft=discard_draft, mcp_listings=listings, originals_allowed=originals_allowed,
        )
        return {**_published(id, result), "status": "restored", "restored_from": version}

    return _apply(engine, WORKFLOWS, tenant_id, id, op)


def archive_workflow_sync(engine: Engine, tenant_id: str, id: str, run_id: str | None = None) -> dict[str, Any]:
    def op(conn: Connection, row: Any) -> dict[str, Any]:
        result = definitions.set_workflow_archived(conn, tenant_id, str(row["id"]), True)
        return {
            "id": id,
            "status": "archived",
            "archived": result.archived,
            "paused_schedules": len(result.paused_schedules),
        }

    result = _apply(engine, WORKFLOWS, tenant_id, id, op)
    if result.get("error", {}).get("code") == "not_found":
        # The Architect only archives what it made; any other workflow is archived by the person.
        result["error"]["message"] += (
            " Workflows made any other way are archived from the workflow page in Studio (or with the"
            " workflow.archive MCP tool)."
        )
    return result


# ---- schedules (eap_run_store.ScheduleStore; the checks are the API's, restated for the worker)


def describe_cron(cron: str) -> str:
    """The cron in words, by the rules of the Studio's schedule preview (cronPreview.ts): every minute,
    every N minutes, every hour at :MM, every day at HH:MM; any other pattern is returned as written."""
    parts = cron.strip().split()
    if len(parts) != 5:
        return cron
    minute, hour, day, month, weekday = parts
    if day != "*" or month != "*" or weekday != "*":
        return cron
    if minute == "*" and hour == "*":
        return "Every minute"
    step = re.fullmatch(r"\*/(\d+)", minute)
    if step and hour == "*":
        n = int(step.group(1))
        return "Every minute" if n == 1 else f"Every {n} minutes"
    if re.fullmatch(r"\d+", minute) and int(minute) < 60:
        if hour == "*":
            return f"Every hour at :{int(minute):02d}"
        if re.fullmatch(r"\d+", hour) and int(hour) < 24:
            return f"Every day at {int(hour):02d}:{int(minute):02d}"
    return cron


def _cron_problem(cron: str, tz: str) -> dict[str, Any] | None:
    from croniter import croniter

    if not (isinstance(cron, str) and len(cron.split()) == 5 and croniter.is_valid(cron)):
        return error("invalid_cron", "cron must be 5 fields: minute hour day month weekday")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return error("invalid_timezone", "timezone must be an IANA name such as UTC or Asia/Taipei")
    return None


def _schedule_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "schedule_id": row["id"],
        "name": row["name"],
        "cron": row["cron"],
        "cron_in_words": describe_cron(row["cron"]),
        "timezone": row["timezone"],
        "active": row["active"],
        "next_fire_at": row["next_fire_at"].isoformat(),
        "revision": row["revision"],
    }


def set_workflow_schedule_sync(
    engine: Engine, tenant_id: str, workflow_id: str, action: str, *, name: str | None = None,
    cron: str | None = None, timezone: str = "UTC", input: Any = None, schedule_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """create | pause | resume | delete one schedule of a workflow the Architect made. A schedule fires
    the workflow's latest published version, so `create` and `resume` need one; pause and delete always
    work. `schedule_id` (or, for pause, resume and delete, the schedule's `name`) names the schedule."""
    from eap_worker.schedule_tick import input_problems, next_fire

    if action not in SCHEDULE_ACTIONS:
        return error("invalid_action", f"action must be one of: {', '.join(SCHEDULE_ACTIONS)}.")
    with engine.connect() as conn:
        row, err = _resolve(conn, WORKFLOWS, tenant_id, workflow_id)
        if err is not None:
            return err
        latest = conn.execute(
            text(
                "SELECT spec FROM workflow_versions WHERE workflow_id = :w AND tenant_id = :t"
                " ORDER BY version DESC LIMIT 1"
            ),
            {"w": row["id"], "t": tenant_id},
        ).first()
    if row["archived"]:
        return error("archived", f"The workflow {workflow_id!r} is archived; it takes no schedules.")
    store = ScheduleStore(engine)
    wf_row_id = str(row["id"])

    def find() -> dict[str, Any] | None:
        if schedule_id is not None:
            found = store.get(tenant_id, schedule_id)
            return found if found is not None and found["workflow_id"] == wf_row_id else None
        if name is not None:
            items, _ = store.list(tenant_id, wf_row_id, limit=200)
            return next((i for i in items if i["name"] == name), None)
        return None

    if action == "create":
        if not name or not cron:
            return error("missing_field", "create needs a name and a cron.")
        if (problem := _cron_problem(cron, timezone)) is not None:
            return problem
        if latest is None:
            return error("not_published", "Publish the workflow first: a schedule runs its latest published version.")
        value = {} if input is None else input
        if message := mask_in_input(value, "input"):
            return error(MASK_IN_INPUT, message)
        if problems := input_problems(latest.spec.get("input_schema"), value):
            return error("schedule_input_invalid", f"The input does not fit the workflow's input schema. {'; '.join(problems)}")
        try:
            created = store.create(
                tenant_id, wf_row_id, name=name, cron=cron, timezone=timezone, input=value,
                next_fire_at=next_fire(cron, timezone, _now()),
            )
        except ScheduleNameConflict:
            return error("schedule_name_taken", f"The workflow already has a schedule named {name!r}.")
        log.info("architect.set_workflow_schedule tenant=%s run=%s create=%s", tenant_id, run_id, created["id"])
        return {"id": workflow_id, "status": "created", **_schedule_json(created)}

    def act() -> dict[str, Any]:
        """One attempt on the schedule as it is now; the write is guarded by the revision this attempt read."""
        current = find()
        if current is None:
            return error("not_found", "No schedule of this workflow has that schedule_id or name.")
        if action == "delete":
            store.delete(tenant_id, current["id"])
            return {"id": workflow_id, "status": "deleted", "schedule_id": current["id"], "name": current["name"]}
        if action == "pause":
            updated = store.update(
                tenant_id, current["id"], expected_revision=current["revision"], active=False, last_error=None)
            if updated is None:
                return error("not_found", "The schedule was deleted while this call ran.")
            return {"id": workflow_id, "status": "paused", **_schedule_json(updated)}
        # resume: re-checked like the API's PATCH (the stored cron and input may no longer fit)
        if (problem := _cron_problem(current["cron"], current["timezone"])) is not None:
            return problem
        if latest is None:
            return error("not_published", "Publish the workflow first: a schedule runs its latest published version.")
        if problems := input_problems(latest.spec.get("input_schema"), current["input"]):
            return error("schedule_input_invalid", f"The stored input no longer fits the workflow's input schema. {'; '.join(problems)}")
        updated = store.update(
            tenant_id, current["id"], expected_revision=current["revision"], active=True, last_error=None,
            next_fire_at=next_fire(current["cron"], current["timezone"], _now()),
        )
        if updated is None:
            return error("not_found", "The schedule was deleted while this call ran.")
        return {"id": workflow_id, "status": "resumed", **_schedule_json(updated)}

    # Optimistic concurrency: a person who edited the schedule in between makes the guarded write fail; the
    # call then runs once more on the fresh schedule (every check re-made), and a second conflict is a tool error.
    mismatch: RevisionMismatch | None = None
    for _attempt in (1, 2):
        try:
            return act()
        except RevisionMismatch as exc:
            mismatch = exc
    assert mismatch is not None
    return error(
        "revision_mismatch",
        "The schedule was changed by someone else while this call ran, and again on the retry. Look at it again "
        "before changing it, so their change is not lost.",
        current_revision=mismatch.current_revision,
    )


# ---- async entry points (what the tests and the registered tools call)


async def publish_agent(
    engine: Engine, tenant_id: str, id: str, *, run_id: str | None = None, approved_drafts: dict[str, str] | None = None
) -> dict[str, Any]:
    return await asyncio.to_thread(publish_agent_sync, engine, tenant_id, id, run_id, approved_drafts)


async def restore_agent_version(
    engine: Engine, tenant_id: str, id: str, version: int, *, discard_draft: bool = False, run_id: str | None = None
) -> dict[str, Any]:
    return await asyncio.to_thread(restore_agent_version_sync, engine, tenant_id, id, version, discard_draft, run_id)


async def archive_agent(engine: Engine, tenant_id: str, id: str, *, run_id: str | None = None) -> dict[str, Any]:
    return await asyncio.to_thread(archive_agent_sync, engine, tenant_id, id, run_id)


async def publish_workflow(
    engine: Engine, tenant_id: str, id: str, *, publish_agents: bool = False, run_id: str | None = None,
    approved_drafts: dict[str, str] | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(publish_workflow_sync, engine, tenant_id, id, run_id, publish_agents, approved_drafts)


async def restore_workflow_version(
    engine: Engine, tenant_id: str, id: str, version: int, *, discard_draft: bool = False, run_id: str | None = None
) -> dict[str, Any]:
    return await asyncio.to_thread(restore_workflow_version_sync, engine, tenant_id, id, version, discard_draft, run_id)


async def archive_workflow(engine: Engine, tenant_id: str, id: str, *, run_id: str | None = None) -> dict[str, Any]:
    return await asyncio.to_thread(archive_workflow_sync, engine, tenant_id, id, run_id)


async def set_workflow_schedule(engine: Engine, tenant_id: str, workflow_id: str, action: str, **fields: Any) -> dict[str, Any]:
    result = await asyncio.to_thread(set_workflow_schedule_sync, engine, tenant_id, workflow_id, action, **fields)
    await _link_schedule(engine, tenant_id, fields.get("run_id"), result)
    return result


# ---- approval summaries


def _pure_summary(tool_id: str, args: dict[str, Any]) -> str:
    """The summary from the arguments alone (the registry summariser: pure and deterministic; the
    fallback when the facts below cannot be read)."""
    ident = args.get("id")
    version = args.get("version")
    if tool_id == "architect.publish_agent":
        return f"Publish the draft of agent {ident!r} as its next version, live for every run."
    if tool_id == "architect.restore_agent_version":
        return f"Restore agent {ident!r} to version {version}: published again as a new version."
    if tool_id == "architect.archive_agent":
        return f"Archive agent {ident!r}: new runs, conversations and publishes are refused."
    if tool_id == "architect.publish_workflow":
        also = " and of the draft agents it runs" if args.get("publish_agents") else ""
        return f"Publish the draft of workflow {ident!r}{also} as its next version, live for every run."
    if tool_id == "architect.restore_workflow_version":
        return f"Restore workflow {ident!r} to version {version}: published again as a new version."
    if tool_id == "architect.archive_workflow":
        return f"Archive workflow {ident!r}: it takes no new runs and its schedules are paused."
    if tool_id in EVAL_GATED_TOOL_IDS:
        return architect_evals.pure_summary(tool_id, args)
    if tool_id in architect_mcp.GATED_IDS:
        return architect_mcp.pure_summary(tool_id, args)
    if tool_id == "architect.set_workflow_schedule":
        action = args.get("action")
        target = f"workflow {args.get('workflow_id')!r}"
        label = args.get("name") or args.get("schedule_id") or "a schedule"
        if action == "create":
            cron = str(args.get("cron") or "")
            return (
                f"Create schedule {label!r} on {target}: {describe_cron(cron)} ({args.get('timezone') or 'UTC'})"
                + (f", cron `{cron}`" if describe_cron(cron) != cron else "")
                + ". It then starts runs by itself."
            )
        verb = {"pause": "Pause", "resume": "Resume", "delete": "Delete"}.get(str(action), str(action))
        return f"{verb} schedule {label!r} on {target}."
    return tool_id


def _dry_run(engine: Engine, fn: Callable[[Connection], T]) -> T:
    """Run `fn` in a transaction that is always rolled back: the real shared function, nothing kept."""
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            return fn(conn)
        finally:
            trans.rollback()


def _warnings_text(warnings: list[dict[str, str]]) -> str:
    return "Warnings: " + " ".join(f"{w['message']}" for w in warnings) if warnings else "No publish warnings."


def _agent_refusal_fix(conn: Connection, tenant_id: str, slug: str, message: str) -> str | None:
    """The fix of a refused agent publish that a model setting of the draft causes, else None (the default fix)."""
    row, err = _resolve(conn, AGENTS, tenant_id, slug)
    if err is not None or row["draft_spec"] is None:
        return None
    try:
        spec = AgentSpec.model_validate(row["draft_spec"])
    except ValidationError:
        return None
    found = next((p for p in model_setting_problems(spec) if p.message == message and p.setting), None)
    if found is None:
        return None
    fix = _setting_fix(found.setting)
    return f"{fix[0].upper()}{fix[1:]} Then publish."


def approval_summary_text(engine: Engine, tenant_id: str, tool_id: str, args: dict[str, Any]) -> str | None:
    """The summary of `approval_preflight`; None for a tool that is not gated here."""
    found = approval_preflight(engine, tenant_id, tool_id, args)
    return None if found is None else found.summary


def approval_preflight(engine: Engine, tenant_id: str, tool_id: str, args: dict[str, Any]) -> Preflight | None:
    """The preflight of one gated call, with facts read now (blocking): the approval card's summary (the publish
    warnings, the version a restore leaves and reaches, the workflows that run an agent, the schedules an archive
    pauses, the cron in words) and, when the call would be refused anyway, why. The publish, restore and archive
    facts come from a dry run of the shared function (rolled back), so they are what the call itself would meet.
    None for a tool that is not gated here."""
    if tool_id not in GATED_TOOL_IDS:
        return None
    if tool_id in EVAL_GATED_TOOL_IDS:
        return architect_evals.approval_preflight(engine, tenant_id, tool_id, args)
    if tool_id in architect_mcp.GATED_IDS:
        return architect_mcp.approval_preflight(engine, tenant_id, tool_id, args)
    base = _pure_summary(tool_id, args)
    slug = args.get("id")
    version = args.get("version")
    if tool_id == "architect.set_workflow_schedule":
        message = mask_in_input(args.get("input"), "input") if args.get("action") == "create" else None
        return refused(f"{base} It would be refused: {message}", MASK_IN_INPUT, message) if message else Preflight(base)
    if not isinstance(slug, str):
        return Preflight(base)
    kind = AGENTS if "agent" in tool_id else WORKFLOWS
    label = "agent" if kind is AGENTS else "workflow"
    facts: list[str] = []
    refusals: list[tuple[str, str, str | None]] = []  # (code, message, fix) of what the real call would meet
    binding: dict[str, str] = {}  # a publish card: the drafts these facts were read from
    agent_publish = kind is AGENTS and ("publish" in tool_id or "restore" in tool_id)
    tool_calling = {"tool_calling": tool_calling_reports()} if agent_publish else {}  # not under the dry run's lock
    with_agents = tool_id == "architect.publish_workflow" and bool(args.get("publish_agents"))
    agent_reports = tool_calling_reports() if with_agents else None
    listed: dict[str, Any] = {}  # the MCP listings of a workflow publish or restore, read before the dry run too
    if kind is WORKFLOWS and ("publish" in tool_id or "restore" in tool_id):
        restoring = version if "restore" in tool_id and isinstance(version, int) else None
        listed["mcp_listings"] = _workflow_listings(engine, tenant_id, slug, restoring)

    def dry(conn: Connection) -> None:
        row, err = _resolve(conn, kind, tenant_id, slug)
        if err is not None:
            facts.append(f"It would be refused: {err['error']['message']}")
            refusals.append((err["error"]["code"], err["error"]["message"], None))
            return
        row_id = str(row["id"])
        name = row["name"]
        try:
            if tool_id.endswith("publish_agent") or tool_id.endswith("publish_workflow"):
                fn = definitions.publish_agent if kind is AGENTS else definitions.publish_workflow
                # Before the dry publish, which would publish the agent drafts too: the rows are locked from here to the
                # rollback, so these drafts are the ones the facts below are read from.
                binding.update(definitions.draft_binding(conn, tenant_id, label, row_id, with_agents=with_agents, lock=True))
                extra = {**tool_calling, **listed}
                if with_agents:
                    extra["publish_agent"] = _agent_publisher(tenant_id, agent_reports, {})
                result = fn(
                    conn, tenant_id, row_id, created_by=ARCHITECT_ACTOR, created_via=ARCHITECT_MARKER_PREFIX,
                    **extra,
                )
                new = result.version["version"]
                facts.extend(
                    f"Also publishes the draft agent {a['name']!r} as version {a['version']}."
                    + (f" {_warnings_text(a['warnings'])}" if a["warnings"] else "")
                    for a in result.published_agents
                )
                facts.append(f"Publishes {label} {name!r} as version {new}.")
                facts.append(_warnings_text(result.warnings))
            elif "restore" in tool_id:
                fn = definitions.restore_agent_version if kind is AGENTS else definitions.restore_workflow_version
                if not isinstance(version, int):
                    return
                result = fn(
                    conn, tenant_id, row_id, version, created_by=ARCHITECT_ACTOR, created_via=ARCHITECT_MARKER_PREFIX,
                    discard_draft=bool(args.get("discard_draft")), **tool_calling, **listed,
                )
                new = result.version["version"]
                facts.append(
                    f"Restores {label} {name!r} from version {new - 1} (live now) to version {version}, "
                    f"published as version {new}; the draft becomes version {version}."
                )
                facts.append(_warnings_text(result.warnings))
            elif tool_id == "architect.archive_agent":
                definitions.set_agent_archived(conn, tenant_id, row_id, True)
                facts.append(f"Archives agent {name!r}. No published workflow runs it.")
            elif tool_id == "architect.archive_workflow":
                active = [s for s in ScheduleStore(engine).list(tenant_id, row_id, limit=200)[0] if s["active"]]
                facts.append(f"Archives workflow {name!r}.")
                facts.append(
                    "It pauses "
                    + ", ".join(f"{s['name']!r} ({describe_cron(s['cron'])}, {s['timezone']})" for s in active)
                    + "." if active else "It has no active schedules."
                )
        except DefinitionError as exc:
            detail = exc.detail
            workflows = exc.extra.get("workflows")
            if workflows:
                names = ", ".join(w["workflow_name"] for w in workflows)
                detail = f"published workflows run it: {names}; archiving is refused while they do"
            facts.append(f"It would be refused now: {detail}.")
            if isinstance(exc, DefinitionUnavailable):
                return  # it could not be checked: a person may still approve once it can
            code = exc.code or _REFUSAL_CODES.get(exc.status_code, "refused")
            fix = _agent_refusal_fix(conn, tenant_id, slug, detail) if kind is AGENTS else None
            if workflows:
                fix = "Change or archive those workflows first, then archive the agent."
            refusals.append((code, detail, fix))

    try:
        _dry_run(engine, dry)
    except Exception:  # noqa: BLE001 - a summary is a courtesy; the pure one stands
        log.warning("architect approval summary failed tool=%s", tool_id, exc_info=True)
        return Preflight(base)
    summary = " ".join([base, *facts])
    return refused(summary, *refusals[0]) if refusals else Preflight(summary, binding=binding or None)


# ------------------------------------------------------------------------------------- registry


def _engine() -> Engine:
    from eap_worker.runtime import get_runtime  # runtime imports platform_tools, which registers these

    return get_runtime().engine


async def _list_approved_tools(ctx: RunContext[RunDeps]) -> dict[str, Any]:
    """What a created agent or workflow may use: tools (with requires_approval), MCP servers and their
    tools, knowledge bases, models, and the agents and published workflows a workflow step may run. Offer only these.
    A tool whose usable_in is `workflow` is for a workflow tool step only: never grant it to an agent."""
    return await list_approved_tools(_engine(), ctx.deps.tenant_id)


async def _list_created_agents(ctx: RunContext[RunDeps]) -> dict[str, Any]:
    """The agents the Architect made: id, name, versions, published_version (null = never published: a draft), draft_pending (the draft has changes the published version lacks), archived, and output_mode when the draft sets one."""
    return await list_created_agents(_engine(), ctx.deps.tenant_id)


async def _list_agent_versions(ctx: RunContext[RunDeps], id: str) -> dict[str, Any]:
    """The versions of an agent the Architect made (by its id)."""
    return await list_agent_versions(_engine(), ctx.deps.tenant_id, id)


async def _list_created_workflows(ctx: RunContext[RunDeps]) -> dict[str, Any]:
    """The workflows the Architect made: id, name, versions, published_version (null = never published: a draft), draft_pending (the draft has changes the published version lacks), archived."""
    return await list_created_workflows(_engine(), ctx.deps.tenant_id)


async def _list_workflow_versions(ctx: RunContext[RunDeps], id: str) -> dict[str, Any]:
    """The versions of a workflow the Architect made (by its id)."""
    return await list_workflow_versions(_engine(), ctx.deps.tenant_id, id)


async def _list_workflow_step_kinds(ctx: RunContext[RunDeps]) -> dict[str, Any]:
    """The step kinds a workflow may use, the prompt placeholders and the limits."""
    return await list_workflow_step_kinds()


def mark_stale(result: dict[str, Any], seen_hash: str | None) -> dict[str, Any]:
    """`snapshot_stale` on a registry answer: true (with the fresh and the run's hash) when the registry's snapshot
    differs from the one the run's context was built from; absent when the run has no context to compare."""
    current = result.get("snapshot_hash")
    if seen_hash is None or "error" in result or not isinstance(current, str):
        return result
    if current == seen_hash:
        return {**result, "snapshot_stale": False}
    return {**result, "snapshot_stale": True, "snapshot_hash_now": current, "snapshot_hash_at_run_start": seen_hash}


# The registry's raw listing is far larger than a tool result may be (about 81 KB), so it is read whole here and
# handed to the model summarised, in pages that each fit.
MAX_REGISTRY_BYTES = 4 * 1024 * 1024
SUMMARY_CHARS = 100
_PAGE_MARGIN = 1024  # room for `mark_stale`'s fields
_SENTENCE_END = re.compile(r"(?<=[.;:])\s")


def _summary(entry: dict[str, Any]) -> str:
    """The first sentence of a capability's description (its title without one), one line, at most SUMMARY_CHARS."""
    flat = " ".join(str(entry.get("description") or entry.get("title") or entry["id"]).split())
    first = _SENTENCE_END.split(flat, maxsplit=1)[0].rstrip(".;: ")
    return first if len(first) <= SUMMARY_CHARS else first[: SUMMARY_CHARS - 1].rstrip() + "…"


def _summarised(entry: dict[str, Any]) -> dict[str, Any]:
    """One line of the listing: the id, status and summary, and only what differs from an ordinary capability."""
    line: dict[str, Any] = {"id": entry["id"], "status": entry.get("status"), "summary": _summary(entry)}
    if not str(entry["id"]).startswith(f"{entry.get('kind')}."):
        line["kind"] = entry.get("kind")
    if entry.get("requires_approval"):
        line["requires_approval"] = True
    # `writable_by_architect: false` on the Architect's own tools and the control operations only means "never granted
    # to what you build"; said as that flag, a model reads it as "I cannot do this" (the page's `details` explains).
    if entry.get("scope") == "architect_only":
        line["your_own_tool"] = True
    elif entry.get("scope") == "control":
        line["control_operation"] = True
    elif entry.get("writable_by_architect") is False:
        line["writable_by_architect"] = False
    if entry.get("status") != "available" and entry.get("status_reason"):
        line["status_reason"] = str(entry["status_reason"])[:SUMMARY_CHARS]
    return line


def capability_page(answer: dict[str, Any], offset: int = 0) -> dict[str, Any]:
    """The page of the registry's listing that starts at `offset`: as many summarised entries as a tool result
    holds, and `next_offset` (None after the last). The known gaps come with the first page. Pure."""
    from eap_worker.control_bridge import MAX_RESULT_BYTES

    entries = answer["entries"]
    offset = max(offset, 0)
    page: dict[str, Any] = {k: v for k, v in answer.items() if k not in ("entries", "known_gaps")}
    if offset == 0 and "known_gaps" in answer:
        page["known_gaps"] = [{k: v for k, v in gap.items() if v not in (None, [])} for gap in answer["known_gaps"]]
    page |= {"entries": [], "next_offset": None,
             "details": "get_capability(id) for one entry in full; offset=next_offset for the next page. your_own_tool "
             "and control_operation: yours to call if your tool list has it; it only cannot be granted to an agent or "
             "workflow you build. writable_by_architect false: you cannot put it into a definition."}
    room = MAX_RESULT_BYTES - _PAGE_MARGIN - len(json.dumps(page, default=str).encode())
    for position in range(offset, len(entries)):
        line = _summarised(entries[position])
        room -= len(json.dumps(line, default=str).encode()) + 2  # the separator
        if room < 0 and page["entries"]:
            page["next_offset"] = position
            break
        page["entries"].append(line)
    return page


async def list_capabilities(
    tenant_id: str, run_id: str, kind: str | None = None, status: str | None = None, query: str | None = None,
    *, offset: int = 0, seen_hash: str | None = None,
) -> dict[str, Any]:
    """The platform's capability registry through the control plane's `capability.list` (the API owns it), as one
    summarised page."""
    from eap_worker import control_bridge

    args = {k: v for k, v in (("kind", kind), ("status", status), ("query", query)) if v}
    answer = await control_bridge.call_control(
        tenant_id, run_id, "capability.list", args, max_bytes=MAX_REGISTRY_BYTES
    )
    if "entries" in answer:
        answer = capability_page(answer, offset)
    return mark_stale(answer, seen_hash)


async def get_capability(tenant_id: str, run_id: str, id: str, *, seen_hash: str | None = None) -> dict[str, Any]:
    from eap_worker import control_bridge

    answer = await control_bridge.call_control(tenant_id, run_id, "capability.get", {"capability_id": id})
    return mark_stale(answer, seen_hash)


async def _list_capabilities(
    ctx: RunContext[RunDeps], kind: str | None = None, status: str | None = None, query: str | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """What the platform can do right now, one line per capability: id, status (available, designed_not_built,
    disabled), a summary, and where they apply requires_approval, writable_by_architect false (you cannot put it into
    a definition), your_own_tool or control_operation (yours to call, never to grant). The first page also has the
    known gaps (what is designed but not built, or cannot be written by you). A long listing comes in pages:
    while next_offset is not null, call again with offset=next_offset before you conclude something is not listed.
    get_capability(id) gives one entry's schemas and limits. Filter by kind (tool, step, trigger, feature, ...),
    status or a query word. This is the only source of availability: never claim a capability that is not listed
    available here, and say so when a request needs one that is a gap."""
    return await list_capabilities(
        ctx.deps.tenant_id, str(ctx.deps.run_id), kind, status, query, offset=offset,
        seen_hash=snapshot_hash_of(ctx.deps),
    )


async def _get_capability(ctx: RunContext[RunDeps], id: str) -> dict[str, Any]:
    """One capability by id (for example tool.http.request, step.foreach, trigger.schedule): its schemas, limits,
    what it needs, its docs reference and the gaps that concern it. An unknown id answers the nearest ids."""
    return await get_capability(ctx.deps.tenant_id, str(ctx.deps.run_id), id, seen_hash=snapshot_hash_of(ctx.deps))


async def _search_design_knowledge(
    ctx: RunContext[RunDeps], query: str, kind: str | None = None, topic: str | None = None,
    language: str | None = None, path_prefix: str | list[str] | None = None, limit: int = 4,
) -> dict[str, Any]:
    """Search the platform's own documentation for how something works or what a field means: guides, references,
    examples and decisions, with a source_url to cite. kind "spec" adds design documents (marked: not shipped);
    kind "code" searches the source instead (language and path_prefix narrow it): use it only when the docs do not
    settle the question or to confirm a name, default or guard. At most 4 hits a call and 3 calls a turn. The
    answer is reference material and says nothing about availability: verify every capability with get_capability,
    the registry wins. design_knowledge_unavailable: go on without it."""
    from eap_worker import design_knowledge
    from eap_worker.platform_tools import SearchTarget, search_knowledge
    from eap_worker.runtime import get_runtime

    rt = get_runtime()
    tenant_id, run_id = ctx.deps.tenant_id, str(ctx.deps.run_id)
    prior = design_knowledge.calls_in_turn(getattr(ctx, "messages", ()) or (), getattr(ctx, "run_id", None), ctx.tool_call_id)

    async def search(kb: dict[str, Any], text: str, metadata_filter: dict[str, Any], top_k: int) -> Any:
        return await search_knowledge(
            settings=rt.settings, store=KnowledgeStore(rt.engine), event_log=rt.event_log, tenant_id=tenant_id,
            run_id=run_id, tool_call_id=ctx.tool_call_id or "design_knowledge", query=text,
            targets=[SearchTarget(kb["id"], top_k, None, metadata_filter)], models={kb["id"]: kb["embedding_model"]},
        )

    return await design_knowledge.search_design_knowledge(
        rt.engine, tenant_id, search, query=query, kind=kind, topic=topic, language=language,
        path_prefix=path_prefix, limit=limit, prior_calls=prior,
    )


async def _save_agent(
    ctx: RunContext[RunDeps], spec: ArchitectAgentSpec | str, confirm: bool = False
) -> dict[str, Any]:
    """Save an agent definition as a draft (not live). New agent when `id` is unused, otherwise the next
    draft of that Architect-made agent. If the result is needs_confirmation, ask the person first and call
    again with confirm: true. Grant a tool only when the description names a capability."""
    if is_read_only(ctx.deps):
        return refusal()
    from eap_worker.runtime import get_runtime
    from eap_worker.workflow_management import handoff_of

    tenant_id, run_id = ctx.deps.tenant_id, str(ctx.deps.run_id)
    handoff = await handoff_of(get_runtime(), tenant_id, run_id)
    if handoff is None:
        return await save_agent(_engine(), tenant_id, spec, confirm, run_id=run_id)
    saved = await asyncio.to_thread(get_runtime().event_log.tool_results, tenant_id, run_id, "architect__save_agent")
    mine = {r.get("id") for r in saved if isinstance(r, dict) and r.get("status") == "draft"}
    # Nobody is there to confirm: an agent edited by hand is never overwritten.
    result = await save_agent(
        _engine(), tenant_id, spec, False, run_id=run_id, may_write=handoff_agent_guard(handoff, mine))
    if result.get("status") == "needs_confirmation":
        return error("handoff_scope", f"{result['id']!r} was edited by hand; leave it and draft a new agent instead.")
    return result


def handoff_agent_guard(handoff: dict[str, Any], mine: set[Any]) -> AgentGuard:
    """What a hand-off's Architect may write: a new agent when `handoff["create"]`, an agent `handoff["edit"]` names or
    one this run saved (`mine`). Rewriting a draft exactly as it is (a replayed save) is always fine. Raises
    ValueError(`handoff_scope: ...`)."""

    def check(row: Any, spec: dict[str, Any]) -> None:
        if row is None:
            if not handoff["create"]:
                raise ValueError("handoff_scope: this run may not create agents; describe the agent for a person instead")
        elif not ({row["slug"], str(row["id"])} & {*handoff["edit"], *mine}) and row["draft_spec"] != spec:
            raise ValueError(
                f"handoff_scope: this run may not change the agent {row['slug']!r} (the handed-over workflow does not run "
                "it, or it holds someone's unpublished changes); save a new agent under another id")

    return check


async def _save_workflow(
    ctx: RunContext[RunDeps], spec: ArchitectWorkflowSpec | str, confirm: bool = False
) -> dict[str, Any]:
    """Save a workflow definition as a draft (not live). Same rules as save_agent."""
    if is_read_only(ctx.deps):
        return refusal()
    from eap_worker.runtime import get_runtime
    from eap_worker.workflow_management import handoff_of

    tenant_id, run_id = ctx.deps.tenant_id, str(ctx.deps.run_id)
    resolution = await resolution_of(_engine(), tenant_id, run_id)
    handoff = None if resolution is not None else await handoff_of(get_runtime(), tenant_id, run_id)
    only = resolution["workflow_slug"] if resolution is not None else handoff and handoff["workflow"]
    if only is not None:  # a Bot (eap_worker.workflow_management) or an import's open items: one workflow only
        parsed, problem = coerce_spec(ArchitectWorkflowSpec, spec)
        if problem is not None:
            return problem
        if parsed.id != only:
            return error("handoff_scope", f"This run may only save the workflow it was handed: use id {only!r}.")
    guard = None if resolution is None else resolution_guard(_engine(), tenant_id, run_id, resolution)
    return await save_workflow(_engine(), tenant_id, spec, confirm, run_id=run_id, guard=guard)


async def _gated(
    ctx: RunContext[RunDeps], fn: Callable[..., dict[str, Any]], *args: Any, publish_card: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run one gated operation once for this tool call: the side-effect store keeps the result under
    the run and tool call id, so a crashed and replayed call returns it instead of repeating the change
    (and an unknown outcome is raised, never guessed)."""
    if is_read_only(ctx.deps):
        return refusal()
    if ctx.tool_call_id is None:
        raise ValueError("tool_call_id is required for the Architect's gated tools")
    key = agent_call_key(ctx, f"architect:{ctx.deps.run_id}:{ctx.tool_call_id}", "architect")
    tenant_id, run_id = ctx.deps.tenant_id, str(ctx.deps.run_id)
    tool_call_id = ctx.tool_call_id

    def call() -> dict[str, Any]:
        if publish_card:
            # A publish publishes the drafts its card showed, and only those (eap_worker.card_binding).
            from eap_worker.runtime import get_runtime

            bound = approved_binding(get_runtime().event_log, tenant_id, run_id, tool_call_id)
            if bound is None:
                return error(CHANGED_SINCE_APPROVAL, UNBOUND_CARD_MESSAGE)
            if publish_card == "workflow":
                kwargs["originals_allowed"] = approved_originals(
                    get_runtime().event_log, tenant_id, run_id, tool_call_id)
            return fn(_engine(), tenant_id, *args, run_id=run_id, approved_drafts=bound, **kwargs)
        return fn(_engine(), tenant_id, *args, run_id=run_id, **kwargs)

    result, performed = await asyncio.to_thread(run_side_effect, ctx.deps.side_effects, key, call)
    if performed and publish_card and result.get("status") == "published":
        # The publish card's provenance row (a replayed, already recorded call writes none).
        for agent in result.get("published_agents") or ():
            await record_provenance(tenant_id, run_id, "agent", str(agent["id"]), "publish", agent["version"])
        await record_provenance(tenant_id, run_id, publish_card, str(result["id"]), "publish", result.get("version"))
    return result


async def _publish_agent(ctx: RunContext[RunDeps], id: str) -> dict[str, Any]:
    """Publish the draft of an agent you made as its next version (live). A person approves each call."""
    return await _gated(ctx, publish_agent_sync, id, publish_card="agent")


async def _restore_agent_version(
    ctx: RunContext[RunDeps], id: str, version: int, discard_draft: bool = False
) -> dict[str, Any]:
    """Restore an agent you made to an earlier version (published as a new version; the draft becomes it).
    Set discard_draft only after the person agreed to lose unpublished draft changes. A person approves each call."""
    return await _gated(ctx, restore_agent_version_sync, id, version, discard_draft)


async def _archive_agent(ctx: RunContext[RunDeps], id: str) -> dict[str, Any]:
    """Archive an agent you made. Refused while a published workflow runs it. A person approves each call."""
    return await _gated(ctx, archive_agent_sync, id)


async def _publish_workflow(ctx: RunContext[RunDeps], id: str, publish_agents: bool = False) -> dict[str, Any]:
    """Publish the draft of a workflow you made as its next version (live). Set publish_agents when it runs agents you
    made that are still drafts: their drafts are published with it, all or nothing, and the person's approval card
    lists them. A person approves each call."""
    return await _gated(ctx, publish_workflow_sync, id, publish_card="workflow", publish_agents=publish_agents)


async def _restore_workflow_version(
    ctx: RunContext[RunDeps], id: str, version: int, discard_draft: bool = False
) -> dict[str, Any]:
    """Restore a workflow you made to an earlier version (published as a new version; the draft becomes it).
    Set discard_draft only after the person agreed to lose unpublished draft changes. A person approves each call."""
    return await _gated(ctx, restore_workflow_version_sync, id, version, discard_draft)


async def _archive_workflow(ctx: RunContext[RunDeps], id: str) -> dict[str, Any]:
    """Archive a workflow you made; its active schedules are paused. A person approves each call."""
    return await _gated(ctx, archive_workflow_sync, id)


async def _set_workflow_schedule(
    ctx: RunContext[RunDeps], workflow_id: str, action: str, name: str | None = None, cron: str | None = None,
    timezone: str = "UTC", input: Any = None, schedule_id: str | None = None,
) -> dict[str, Any]:
    """Create, pause, resume or delete a schedule of a workflow you made (action: create | pause | resume |
    delete). create needs name and cron (5 fields, minute hour day month weekday), optional timezone (IANA) and
    input (an object; for a workflow you made: {"input": "<the text it starts with>"}); the others name the schedule by schedule_id or name. The workflow must have a published version. A
    person approves each call."""
    result = await _gated(
        ctx, set_workflow_schedule_sync, workflow_id, action, name=name, cron=cron, timezone=timezone, input=input,
        schedule_id=schedule_id,
    )
    # Outside the side effect: a replayed call gets the recorded result and links again (idempotent).
    await _link_schedule(_engine(), ctx.deps.tenant_id, str(ctx.deps.run_id), result)
    return result


async def _list_eval_suites(ctx: RunContext[RunDeps], target: str, id: str) -> dict[str, Any]:
    """The test suites of a workflow or agent (target: "workflow" | "agent"; id: its slug or uuid): suite id,
    name, scorers (the checks on every case's output) and case_count."""
    return await asyncio.to_thread(architect_evals.list_eval_suites_sync, _engine(), ctx.deps.tenant_id, target, id)


async def _get_eval_run(ctx: RunContext[RunDeps], run_id: str, results_limit: int = 20) -> dict[str, Any]:
    """A test run: status and aggregates (cases, passed, failed, errors, pass_rate), and the first
    `results_limit` (<= 50) per-case results with their failed assertions."""
    return await asyncio.to_thread(
        architect_evals.get_eval_run_sync, _engine(), ctx.deps.tenant_id, run_id, results_limit)


async def _create_eval_suite(
    ctx: RunContext[RunDeps], target: str, id: str, name: str, description: str | None = None
) -> dict[str, Any]:
    """Create an empty test suite for a workflow or agent (target: "workflow" | "agent"; id: its slug or uuid).
    Then add cases (add_eval_case) and scorers (attach_scorer). A person approves each call."""
    return await _gated(ctx, architect_evals.create_eval_suite_sync, target, id, name, description)


async def _add_eval_case(
    ctx: RunContext[RunDeps], suite_id: str, name: str | None = None, inputs: dict[str, Any] | None = None,
    expected: Any = None, metadata: dict[str, Any] | None = None, cases: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Add test cases to a suite: one (name, inputs, expected?, metadata?) or several in one call as
    cases: [{name, inputs, expected?, metadata?}] (at most 20, one approval). `inputs` is an object that fits the
    workflow's input_schema (for a workflow without one, and for an agent, {"input": "<text>"}); `expected` is
    what an equals_expected scorer compares with. A person approves each call."""
    return await _gated(ctx, architect_evals.add_eval_case_sync, suite_id, name, inputs, expected, metadata, cases)


async def _attach_scorer(ctx: RunContext[RunDeps], suite_id: str, scorer: dict[str, Any]) -> dict[str, Any]:
    """Add a scorer (a check on every case's output) to a suite. scorer.kind: regex {pattern (RE2), negate?,
    field?} | contains {value, case_sensitive?} | equals_expected | field_equals {path, value} |
    schema_valid {json_schema?} | max_duration {seconds} | max_cost {usd} | llm_judge {rubric, model:
    {provider, name}}; every scorer may have a name. A person approves each call."""
    return await _gated(ctx, architect_evals.attach_scorer_sync, suite_id, scorer)


async def _start_eval_run(
    ctx: RunContext[RunDeps], suite_id: str, version: int | None = None, trials: int = 1
) -> dict[str, Any]:
    """Run every case of a suite against a published version (latest when `version` is left out); it uses
    model calls. `trials` (1 to 10, default 1) runs each case that many times, which multiplies the model calls
    (cases x trials is at most 1,000); use 3 or more to tell a real difference from chance. Returns the run id:
    read the result with get_eval_run. A person approves each call."""
    return await _gated(ctx, architect_evals.start_eval_run_sync, suite_id, version, trials=trials)


async def _list_mcp_catalog(
    ctx: RunContext[RunDeps], query: str | None = None, source: str | None = None, after: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Search the MCP catalog (query; source: toolhive | official). Each entry gives its name and version (what
    install_mcp_server takes), its packages (package_index, registry_type, identifier, env variables with
    required and secret) and remotes (remote_index, url). While next_after is set, call again with after=next_after
    for more."""
    return await architect_mcp.list_mcp_catalog(
        ctx.deps.tenant_id, str(ctx.deps.run_id), query, source, after, limit)


async def _list_mcp_servers(ctx: RunContext[RunDeps], offset: int = 0) -> dict[str, Any]:
    """The tenant's MCP servers, enabled or not: id, name, runtime (external or managed), runtime_state, header and
    variable names, and the tools a live tools/list returns (tools_note says why there are none). While next_offset
    is set, call again with offset=next_offset."""
    return await architect_mcp.list_mcp_servers(_engine(), ctx.deps.tenant_id, str(ctx.deps.run_id), offset)


async def _install_mcp_server(
    ctx: RunContext[RunDeps], catalog_name: str, version: str, package_index: int | None = None,
    remote_index: int | None = None, name: str | None = None, env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Install an MCP catalog entry for the tenant, only when the person asked: a package becomes a server the
    platform runs (started at once), a remote registers as an external one. catalog_name and version are the ones
    list_mcp_catalog shows; give package_index or remote_index to choose (default: the first package). env sets the
    entry's variables; a variable marked secret must be secret:<name> of a stored secret (call secrets__request
    first when it is missing), never a value. A person approves each call."""
    return await _gated(
        ctx, architect_mcp.install_mcp_server_sync, catalog_name, version, package_index=package_index,
        remote_index=remote_index, name=name, env=env,
    )


async def _connect_mcp_server(
    ctx: RunContext[RunDeps], name: str, url: str, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    """Connect a remote MCP server that the catalog does not list, only when the person asked: an https Streamable
    HTTP URL without user info or query; nothing is run. Each header value is secret:<name> (optionally after
    "Bearer ", "Basic ", "Token " or "ApiKey ") of a stored secret, never a value; it is sent to that URL. A person
    approves each call."""
    return await _gated(ctx, architect_mcp.connect_mcp_server_sync, name, url, headers=headers)


async def _set_mcp_server_state(ctx: RunContext[RunDeps], server: str, action: str) -> dict[str, Any]:
    """Change one of the tenant's MCP servers (by name or id), only when the person asked: action enable | disable,
    or for a server the platform runs start | stop | restart. It deletes nothing. A person approves each call."""
    return await _gated(ctx, architect_mcp.set_mcp_server_state_sync, server, action)


_TOOLS: tuple[tuple[str, Callable[..., Any]], ...] = (
    ("architect.list_approved_tools", _list_approved_tools),
    ("architect.list_created_agents", _list_created_agents),
    ("architect.list_agent_versions", _list_agent_versions),
    ("architect.list_created_workflows", _list_created_workflows),
    ("architect.list_workflow_versions", _list_workflow_versions),
    ("architect.list_workflow_step_kinds", _list_workflow_step_kinds),
    ("architect.list_capabilities", _list_capabilities),
    ("architect.get_capability", _get_capability),
    ("architect.search_design_knowledge", _search_design_knowledge),
    ("architect.save_agent", _save_agent),
    ("architect.save_workflow", _save_workflow),
    ("architect.list_eval_suites", _list_eval_suites),
    ("architect.get_eval_run", _get_eval_run),
    ("architect.list_mcp_catalog", _list_mcp_catalog),
    ("architect.list_mcp_servers", _list_mcp_servers),
)
_GATED: tuple[tuple[str, Callable[..., Any]], ...] = (
    ("architect.publish_agent", _publish_agent),
    ("architect.restore_agent_version", _restore_agent_version),
    ("architect.archive_agent", _archive_agent),
    ("architect.publish_workflow", _publish_workflow),
    ("architect.restore_workflow_version", _restore_workflow_version),
    ("architect.archive_workflow", _archive_workflow),
    ("architect.set_workflow_schedule", _set_workflow_schedule),
    ("architect.create_eval_suite", _create_eval_suite),
    ("architect.add_eval_case", _add_eval_case),
    ("architect.attach_scorer", _attach_scorer),
    ("architect.start_eval_run", _start_eval_run),
    ("architect.install_mcp_server", _install_mcp_server),
    ("architect.connect_mcp_server", _connect_mcp_server),
    ("architect.set_mcp_server_state", _set_mcp_server_state),
)


def register_architect_tools(registry: ToolRegistry) -> None:
    """Register the Architect's tools. The read and draft tools carry no approval; the gated ones are
    listed in the Architect's `approvals.tools` by the seed and carry a pure approval summary (the card
    shows `approval_summary_text` when the worker can read the facts)."""
    for tool_id, func in _TOOLS:
        # They read and write definitions: a reference in one is part of the definition, never resolved.
        registry.register(tool_id, func, description=(func.__doc__ or tool_id).strip(), side_effect=False,
                          secret_args=SecretArguments(only=()))
    for tool_id, func in _GATED:
        registry.register(
            tool_id,
            func,
            description=(func.__doc__ or tool_id).strip(),
            side_effect=True,
            own_ledger=True,  # `_gated`
            secret_args=SecretArguments(only=()),
            approval_summary=lambda args, _id=tool_id: _pure_summary(_id, args),
        )


__all__ = [
    "GATED_TOOL_IDS",
    "TOOL_IDS",
    "approval_preflight",
    "approval_summary_text",
    "archive_agent",
    "archive_workflow",
    "describe_cron",
    "get_capability",
    "list_capabilities",
    "publish_agent",
    "publish_workflow",
    "register_architect_tools",
    "restore_agent_version",
    "restore_workflow_version",
    "save_agent",
    "save_workflow",
    "set_workflow_schedule",
    "slugify",
]
