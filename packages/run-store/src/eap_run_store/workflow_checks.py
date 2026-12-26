"""Workflow publish-time validation, shared by the API's publish route and the Architect's gated
tools (one implementation; see eap_run_store.definitions).

Moved from eap_api.routes.workflows with the module docstring's rules intact (what a spec may point
at, refs into structured agent output, loop caps, publish warnings). Functions that read the
database take a SQLAlchemy `Connection`.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import Connection

from eap_run_store.agent_checks import (
    WARNING_COST_CAP_UNPRICED,
    connection_warning,
    cost_cap_zero_reason,
    draft_hash,
)
from eap_run_store.mcp_publish import server_problems
from eap_run_store.sub_workflows import max_depth, sub_workflow_problems
from eap_schemas import AgentSpec
from eap_schemas import settings as platform_settings
from eap_schemas.http_request import HTTP_REQUEST_TOOL_ID
from eap_schemas.models_policy import ModelPolicy
from eap_run_store.knowledge import KnowledgeStore
from eap_schemas.tools import KB_ORIGINALS_MOVE_TOOL_ID, TOOL_DECLARATIONS, UNSAFE_TOOL_IDS, unavailable_tool_ids, unavailable_tool_message
from eap_schemas.workflow_scope import LOOP_ERROR_MESSAGES
from eap_schemas.workflows import (
    LOOP_STEP_TYPES,
    TODO_TOOL_ID,
    REF_KEY,
    REF_PATTERN,
    TEMPLATE_KEY,
    AgentStep,
    EvaluateStep,
    ForeachStep,
    McpToolStep,
    Step,
    ToolStep,
    WorkflowSpec,
    input_markers,
    is_template,
    iter_refs,
    loop_exit_refs,
    parse_ref,
    run_concurrency,
    static_execution_bound,
    step_targets,
    walk_steps,
)


def allowed_tool_ids() -> frozenset[str] | None:
    """The optional platform tool allowlist (EAP_ALLOWED_TOOLS), as the worker reads it."""
    configured = os.environ.get("EAP_ALLOWED_TOOLS")
    if configured is None:
        return None
    return frozenset(tool_id.strip() for tool_id in configured.split(",") if tool_id.strip())


# Environment caps of loop specs (LP.5, D7a, D10): (variable, default), declared in eap_schemas.settings. Read at every
# publish and run start; a bad value is a SettingError naming the variable. create_app calls
# check_workflow_configuration, so a malformed value fails startup rather than the first publish.
LOOP_ITERATIONS_ENV = ("EAP_WORKFLOW_MAX_LOOP_ITERATIONS", platform_settings.default("EAP_WORKFLOW_MAX_LOOP_ITERATIONS"))
STEP_EXECUTIONS_ENV = ("EAP_WORKFLOW_MAX_STEP_EXECUTIONS", platform_settings.default("EAP_WORKFLOW_MAX_STEP_EXECUTIONS"))
RUN_CONCURRENCY_ENV = ("EAP_WORKFLOW_MAX_RUN_CONCURRENCY", platform_settings.default("EAP_WORKFLOW_MAX_RUN_CONCURRENCY"))
# Inclusive bounds of each cap.
CAP_BOUNDS: dict[str, tuple[int, int]] = {
    name: (int(platform_settings.declared(name).minimum), int(platform_settings.declared(name).maximum))
    for name, _ in (LOOP_ITERATIONS_ENV, STEP_EXECUTIONS_ENV, RUN_CONCURRENCY_ENV)
}


def _env_cap(setting: tuple[str, int]) -> int:
    return platform_settings.get(setting[0])


def check_workflow_configuration() -> None:
    """Fail startup on a malformed EAP_WORKFLOW_MAX_LOOP_ITERATIONS, EAP_WORKFLOW_MAX_STEP_EXECUTIONS,
    EAP_WORKFLOW_MAX_RUN_CONCURRENCY or EAP_WORKFLOW_MAX_DEPTH (ValueError), not at the first publish or run start."""
    for setting in (LOOP_ITERATIONS_ENV, STEP_EXECUTIONS_ENV, RUN_CONCURRENCY_ENV):
        _env_cap(setting)
    max_depth()


def loop_limit_problems(spec: WorkflowSpec) -> list[str]:
    """The platform's loop caps (LP.5): each loop's bound, the static execution bound and the run
    concurrency, one message per problem. Empty for a spec without loops."""
    loops = [step for _, step in walk_steps(spec.steps) if isinstance(step, LOOP_STEP_TYPES)]
    if not loops:
        return []
    problems: list[str] = []
    iterations_cap = _env_cap(LOOP_ITERATIONS_ENV)
    for step in loops:
        field, bound = (
            ("max_items", step.max_items) if isinstance(step, ForeachStep) else ("max_iterations", step.max_iterations)
        )
        if bound > iterations_cap:
            problems.append(
                f"step '{step.id}': {field} {bound} is above this platform's loop limit of {iterations_cap} "
                f"({LOOP_ITERATIONS_ENV[0]})"
            )
    executions, executions_cap = static_execution_bound(spec), _env_cap(STEP_EXECUTIONS_ENV)
    if executions > executions_cap:
        problems.append(
            f"workflow_too_many_executions: {LOOP_ERROR_MESSAGES['workflow_too_many_executions']} "
            f"(up to {executions} step executions, the limit is {executions_cap}, {STEP_EXECUTIONS_ENV[0]})"
        )
    concurrency, concurrency_cap = run_concurrency(spec), _env_cap(RUN_CONCURRENCY_ENV)
    if concurrency > concurrency_cap:
        problems.append(
            f"workflow_concurrency_exceeded: {LOOP_ERROR_MESSAGES['workflow_concurrency_exceeded']} "
            f"(up to {concurrency} iterations at once, the limit is {concurrency_cap}, {RUN_CONCURRENCY_ENV[0]})"
        )
    return problems


def judge_model_problems(spec: WorkflowSpec) -> list[str]:
    """Every `llm_judge` evaluator of an evaluate step (at any depth) names an allowlisted model
    (EAP_ALLOWED_MODELS), as an eval suite's judge must; the worker re-checks at call time."""
    policy: ModelPolicy | None = None
    problems: list[str] = []
    for _, step in walk_steps(spec.steps):
        if not isinstance(step, EvaluateStep):
            continue
        for i, evaluator in enumerate(step.evaluators):
            if evaluator.kind != "llm_judge":
                continue
            policy = policy or ModelPolicy.from_env()
            if not policy.allows(evaluator.model.provider, evaluator.model.name):
                problems.append(
                    f"step '{step.id}': evaluators.{i} (llm_judge): model "
                    f"'{evaluator.model.provider}:{evaluator.model.name}' is not allowed on this platform "
                    "(not in the EAP_ALLOWED_MODELS allowlist)"
                )
    return problems


def _agent_label(conn: Connection, agent_id: str, tenant_id: str) -> str:
    """` ('<slug>', <name>)` for the message about an agent, or "" when it has neither."""
    row = conn.execute(
        text("SELECT slug, name FROM agents WHERE id = :id AND tenant_id = :t"), {"id": agent_id, "t": tenant_id}
    ).first()
    if row is None:
        return ""
    return f" ('{row.slug}', {row.name})" if row.slug else f" ({row.name})"


def unpublished_agents(conn: Connection, spec: WorkflowSpec, tenant_id: str) -> list[dict[str, Any]]:
    """The agents of the spec's unpinned agent steps (at every depth) that exist, are not archived and have no
    published version: `[{step, agent_id, id (slug or None), slug, name}]`, in step order. A workflow DRAFT may name
    them; publishing may not (`agent_not_published`) unless it publishes them too. `id` and `slug` are the same value
    (`id` is what the Architect's format calls an agent)."""
    found: list[dict[str, Any]] = []
    for _, step in walk_steps(spec.steps):
        if not isinstance(step, AgentStep) or step.version is not None:
            continue
        agent_id = str(step.agent_id)
        row = conn.execute(
            text(
                "SELECT slug, name FROM agents WHERE id = :id AND tenant_id = :t AND NOT archived AND NOT EXISTS ("
                "SELECT 1 FROM agent_versions v WHERE v.agent_id = agents.id AND v.tenant_id = :t)"
            ),
            {"id": agent_id, "t": tenant_id},
        ).first()
        if row is not None:
            found.append({"step": step.id, "agent_id": agent_id, "id": row.slug, "slug": row.slug, "name": row.name})
    return found


def agent_step_ids(spec: WorkflowSpec) -> list[str]:
    """The ids of the agents the spec's agent steps run (at every depth), sorted."""
    return sorted({str(step.agent_id) for _, step in walk_steps(spec.steps) if isinstance(step, AgentStep)})


def agents_to_publish(conn: Connection, spec: WorkflowSpec, tenant_id: str) -> list[dict[str, Any]]:
    """`unpublished_agents` once per agent, `[{agent_id, slug, name}]`, in the order a publish of all of them needs:
    an agent that another one of them runs as a tool comes first, else step order."""
    found = {a["agent_id"]: {"agent_id": a["agent_id"], "slug": a["slug"], "name": a["name"]}
             for a in unpublished_agents(conn, spec, tenant_id)}
    if len(found) < 2:
        return list(found.values())
    uses: dict[str, list[str]] = {}
    for agent_id in found:
        draft = conn.execute(
            text("SELECT draft_spec FROM agents WHERE id = :id AND tenant_id = :t"), {"id": agent_id, "t": tenant_id}
        ).scalar()
        refs = (draft or {}).get("agent_tools") or []
        uses[agent_id] = [str(r.get("agent_id")) for r in refs if isinstance(r, dict)]
    ordered: dict[str, dict[str, Any]] = {}
    visiting: set[str] = set()

    def add(agent_id: str) -> None:
        if agent_id in ordered or agent_id in visiting:  # a cycle: its publish is refused with the cycle
            return
        visiting.add(agent_id)
        for child in uses[agent_id]:
            if child in found:
                add(child)
        ordered[agent_id] = found[agent_id]

    for agent_id in found:
        add(agent_id)
    return list(ordered.values())


def unpublished_agent_drafts(conn: Connection, spec: WorkflowSpec, tenant_id: str) -> list[dict[str, Any]]:
    """The agents of the spec's unpinned agent steps that are published but whose draft differs from the latest
    version, `[{agent_id, slug, name, published_version}]`: publishing the workflow leaves that draft alone, so
    its runs use `published_version`."""
    found: dict[str, dict[str, Any]] = {}
    for _, step in walk_steps(spec.steps):
        if not isinstance(step, AgentStep) or step.version is not None or str(step.agent_id) in found:
            continue
        agent_id = str(step.agent_id)
        row = conn.execute(
            text(
                "SELECT a.slug, a.name, a.draft_spec, v.version, v.spec_hash FROM agents a JOIN LATERAL ("
                " SELECT version, spec_hash FROM agent_versions WHERE agent_id = a.id AND tenant_id = :t"
                " ORDER BY version DESC LIMIT 1) v ON true"
                " WHERE a.id = :id AND a.tenant_id = :t AND NOT a.archived AND a.draft_spec IS NOT NULL"
            ),
            {"id": agent_id, "t": tenant_id},
        ).first()
        if row is not None and draft_hash(row.draft_spec) != row.spec_hash:
            found[agent_id] = {"agent_id": agent_id, "slug": row.slug, "name": row.name, "published_version": row.version}
    return list(found.values())


_MODEL_LEVEL_ERRORS = frozenset({"value_error", "assertion_error"})


def tool_input_problems(spec: WorkflowSpec) -> list[str]:
    """Tool steps whose input cannot match the tool's input model whatever the markers resolve to. The
    input is validated as written; an error at or under a `$ref` / `$template` marker (or a model-level
    check over a field that holds one) is skipped, since the value is only known at run time, so a valid
    templated input is never refused. Unknown tools are left to reference_problems."""
    problems: list[str] = []
    for _, step in walk_steps(spec.steps):
        declaration = TOOL_DECLARATIONS.get(step.tool_id) if isinstance(step, ToolStep) else None
        if declaration is None:
            continue
        marked = [
            (field, *path) for field, value in step.input.items() for path, _k, _p in input_markers(value)
        ]
        try:
            declaration.input_model.model_validate(step.input)
        except ValidationError as exc:
            for err in exc.errors():
                loc = tuple(err["loc"])
                if any(loc[: len(m)] == m and (len(loc) > len(m) or err["type"] != "extra_forbidden")
                       for m in marked):
                    continue  # at or under a marker (an unknown FIELD that holds one is still unknown)
                if any(m[: len(loc)] == loc for m in marked) and err["type"] in _MODEL_LEVEL_ERRORS:
                    continue  # a validator over a value that a marker supplies
                where = ".".join(str(part) for part in loc) or "input"
                problems.append(f"step '{step.id}': input '{where}' does not match tool '{step.tool_id}': {err['msg']}")
    return problems


_IDENTIFIER = re.compile(r"^[A-Za-z0-9@._/-]{1,100}$")


def _open_item(step: ToolStep) -> str:
    """The publish refusal of a `todo` step. Its two values are an identifier and a fixed code when the Architect format
    wrote it; a hand-written spec may hold anything, so each is shown only when it looks like one."""
    reason, node = (str(step.input.get(key, "")) for key in ("reason", "source_node_type"))
    about = ""
    if _IDENTIFIER.fullmatch(reason) and _IDENTIFIER.fullmatch(node):
        about = f" {reason} from {node}"
    return f"step '{step.id}': open item (todo):{about}; replace the step before publishing"


def _target_problem(step: ToolStep) -> str | None:
    """What is wrong with what an `http.request` step says to call. Checked here: a model validator is skipped for
    an input that holds a `$ref`. The tool answers `connection_target_invalid` for the same at run time."""
    connection, url, path = (step.input.get(key) for key in ("connection", "url", "path"))
    if connection is None:
        if path is not None:
            return "`path` needs a connection; give a `url`"
        return None if url is not None else "give a `url` or a `connection`"
    if not isinstance(connection, str):
        return "`connection` must be a literal name, not a `$ref` or a `$template`"
    if (url is None) == (path is None):
        return "with a connection give exactly one of path and url"
    return None


def connection_warnings(conn: Connection, spec: WorkflowSpec, tenant_id: str) -> list[dict[str, str]]:
    """One warning per `http.request` step (at every depth) whose connection is missing or cannot be used."""
    warnings: list[dict[str, str]] = []
    for where, _, step in _walk_with_paths(spec.steps):
        if not isinstance(step, ToolStep) or step.tool_id != HTTP_REQUEST_TOOL_ID:
            continue
        name = step.input.get("connection")
        if isinstance(name, str) and (found := connection_warning(conn, tenant_id, name)):
            code, message = found
            warnings.append({"code": code, "path": where, "message": f"step '{step.id}': {message}"})
    return warnings


def originals_targets(spec: WorkflowSpec | dict[str, Any] | None) -> list[str]:
    """The knowledge bases whose originals the spec's `kb.originals.move` steps name (at every depth): what a
    publisher needs rights on. A spec that is not a valid workflow names none (it cannot be published)."""
    if isinstance(spec, dict):
        try:
            spec = WorkflowSpec.model_validate(spec)
        except ValidationError:
            return []
    if spec is None:
        return []
    named = (step.input.get("knowledge_base_id") for _, step in walk_steps(spec.steps)
             if isinstance(step, ToolStep) and step.tool_id == KB_ORIGINALS_MOVE_TOOL_ID)
    return sorted({kb for kb in named if isinstance(kb, str)})


def _originals_problem(conn: Connection, tenant_id: str, step: ToolStep) -> str | None:
    """A `kb.originals.move` step names its knowledge base literally, so publishing can check rights on it."""
    named = step.input.get("knowledge_base_id")
    if named is None:
        return None  # tool_input_problems says it is required
    if not isinstance(named, str):
        return "`knowledge_base_id` must be a literal id, not a `$ref` or a `$template`"
    if not KnowledgeStore(conn.engine).get_knowledge_bases(tenant_id, [named]):
        return f"knowledge base '{named}' does not exist"
    return None


def reference_problems(
    conn: Connection, spec: WorkflowSpec, tenant_id: str, *, lock: bool = False, workflow_id: str | None = None
) -> list[str]:
    """What a spec points at that this tenant cannot run, one message per problem, naming the step:
    agent, tool and workflow steps at every depth (loop bodies included), judge models, and the loop caps.
    `workflow_id`: the workflow being published, so a `workflow` step cannot lead back to it.

    Another tenant's agent reads exactly like a missing one, so nothing about it leaks. With `lock`
    (publish), the referenced agent rows (at every depth) are first locked FOR SHARE until the
    transaction ends, in id order (no deadlock between two publishes): an archive (FOR NO KEY
    UPDATE) of one of them waits for the publish, whose step then shows in the archive's
    referencing workflows, or this check sees `archived`."""
    if lock:
        agent_ids = sorted({str(step.agent_id) for _, step in walk_steps(spec.steps) if isinstance(step, AgentStep)})
        if agent_ids:
            conn.execute(
                text("SELECT id FROM agents WHERE id = ANY(:ids) AND tenant_id = :t ORDER BY id FOR SHARE"),
                {"ids": agent_ids, "t": tenant_id},
            ).all()
    problems: list[str] = loop_limit_problems(spec)
    problems += sub_workflow_problems(conn, spec, tenant_id, workflow_id=workflow_id, lock=lock)
    allowed_tools = allowed_tool_ids()
    missing_tools = unavailable_tool_ids()
    for _, step in walk_steps(spec.steps):
        if isinstance(step, AgentStep):
            agent_id = str(step.agent_id)
            agent = conn.execute(
                text("SELECT archived FROM agents WHERE id = :id AND tenant_id = :t"), {"id": agent_id, "t": tenant_id}
            ).first()
            if agent is None or agent.archived:
                problems.append(f"step '{step.id}': agent '{agent_id}' was not found")
                continue
            if step.version is None:
                has_version = conn.execute(
                    text("SELECT 1 FROM agent_versions WHERE agent_id = :id AND tenant_id = :t LIMIT 1"),
                    {"id": agent_id, "t": tenant_id},
                ).first()
                if has_version is None:
                    problems.append(f"step '{step.id}': agent '{agent_id}' has no published version{_agent_label(conn, agent_id, tenant_id)}")
            elif conn.execute(
                text("SELECT 1 FROM agent_versions WHERE agent_id = :id AND tenant_id = :t AND version = :v"),
                {"id": agent_id, "t": tenant_id, "v": step.version},
            ).first() is None:
                problems.append(f"step '{step.id}': agent '{agent_id}' has no published version {step.version}")
        elif isinstance(step, ToolStep):
            if step.tool_id == HTTP_REQUEST_TOOL_ID and (wrong := _target_problem(step)):
                problems.append(f"step '{step.id}': {wrong}")
            if step.tool_id == KB_ORIGINALS_MOVE_TOOL_ID and (wrong := _originals_problem(conn, tenant_id, step)):
                problems.append(f"step '{step.id}': {wrong}")
            if step.tool_id == TODO_TOOL_ID:
                problems.append(_open_item(step))
            elif step.tool_id not in TOOL_DECLARATIONS:
                problems.append(f"step '{step.id}': tool '{step.tool_id}' does not exist")
            elif step.tool_id in missing_tools:
                problems.append(f"step '{step.id}': {unavailable_tool_message(step.tool_id)}")
            elif allowed_tools is not None and step.tool_id not in allowed_tools:
                problems.append(
                    f"step '{step.id}': tool '{step.tool_id}' is not allowed on this platform "
                    "(not in the EAP_ALLOWED_TOOLS allowlist)"
                )
    problems += server_problems(conn, spec, tenant_id)
    problems += tool_input_problems(spec)
    problems += judge_model_problems(spec)
    return problems


# Publish warnings for refs into agent output (AC.9), {code, path, message} like the agent publish
# warnings; `path` is `steps[<index>]`, the message names the step and the ref.
WARNING_UNPINNED_OUTPUT_REF = "unpinned_agent_output_ref"
WARNING_TEXT_OUTPUT_REF = "text_agent_output_ref"
WARNING_UNLISTED_OUTPUT_FIELD = "unlisted_output_field"


def _schema_types(node: dict[str, Any]) -> set[str] | None:
    """The node's `type` as a set, None when it declares none (anything goes)."""
    declared = node.get("type")
    if declared is None:
        return None
    return {declared} if isinstance(declared, str) else {t for t in declared if isinstance(t, str)}


@dataclass(frozen=True)
class RefProblem:
    """Why a path cannot (blocking) or may not (not blocking) exist in a schema's object."""

    blocking: bool
    message: str


def output_ref_problem(schema: dict[str, Any], segments: list[str]) -> RefProblem | None:
    """Why `segments` (the path after `steps.<id>.output`) may not exist in an object of `schema`,
    or None when the schema lists it. Walks `properties` along the path; a numeric segment steps
    into an array's `items`. It follows the schema as the runtime validates it (Draft 2020-12, where
    a missing `additionalProperties` means true):
    - blocking: the path cannot exist (into a scalar, a named field of an array, or a field not in
      `properties` of an object with `additionalProperties: false`);
    - not blocking: the field is not listed, but the object allows other keys, so the agent may
      still return it (`additionalProperties` absent or true);
    - None: listed all the way, or below a sub-schema that constrains nothing (`true`, or an object
      without `properties`), where any path may exist."""
    node: Any = schema
    walked: list[str] = []
    for seg in segments:
        if not isinstance(node, dict):
            return None  # `true`/missing sub-schema: unconstrained
        types = _schema_types(node)
        if types is not None:
            types = types - {"null"} or {"null"}  # a nullable value is checked as its other type
        where = ".".join(walked) or "the output"
        props = node.get("properties")
        if isinstance(props, dict) and seg in props:
            node = props[seg]
        elif seg.isdigit() and (types is None or "array" in types) and ("items" in node or types == {"array"}):
            node = node.get("items", True)
        elif types is not None and not types & {"object", "array"}:
            kind = "/".join(sorted(types))
            return RefProblem(True, f"'{seg}' does not exist: {where} is a {kind}")
        elif types == {"array"}:
            return RefProblem(True, f"'{seg}' does not exist: {where} is an array (use a numeric index)")
        elif not isinstance(props, dict) and node.get("additionalProperties") is not False:
            return None  # an object that names no fields: anything may be there
        else:
            known = ", ".join(sorted(props)) if isinstance(props, dict) and props else "none"
            if node.get("additionalProperties") is False:
                return RefProblem(True, f"'{seg}' is not a field of {where} (fields: {known})")
            return RefProblem(False, (
                f"'{seg}' is not a listed field of {where} (fields: {known}); the schema allows other "
                "fields, so it resolves only if the agent returns it"
            ))
        walked.append(seg)
    return None


def output_schema_of(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    """A stored agent version spec's structured output JSON Schema, None for a text agent."""
    output = (spec or {}).get("output")
    if isinstance(output, dict) and isinstance(output.get("json_schema"), dict):
        return output["json_schema"]
    return None


def output_fields(schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Every field path of `schema` that a `$ref` can read (`steps.<id>.output.<path>`), depth first;
    an array's items appear under the index `0`. Each entry is {path, type, description?}."""
    fields: list[dict[str, Any]] = []

    def visit(node: Any, prefix: str) -> None:
        if not isinstance(node, dict):
            return
        props = node.get("properties")
        if isinstance(props, dict):
            for name, sub in props.items():
                path = f"{prefix}.{name}" if prefix else name
                entry: dict[str, Any] = {"path": path, "type": sub.get("type") if isinstance(sub, dict) else None}
                if isinstance(sub, dict) and isinstance(sub.get("description"), str):
                    entry["description"] = sub["description"]
                fields.append(entry)
                visit(sub, path)
        items = node.get("items")
        if isinstance(items, dict) and prefix:
            path = f"{prefix}.0"
            fields.append({"path": path, "type": items.get("type")})
            visit(items, path)

    visit(schema, "")
    return fields


def _agent_version(conn: Connection, tenant_id: str, agent_id: str, version: int | None) -> SimpleNamespace | None:
    """The agent's pinned version, or its latest one for `version=None` (None when there is none):
    an object with `.version` and `.spec`."""
    sql = "SELECT version, spec FROM agent_versions WHERE agent_id = :id AND tenant_id = :t"
    params: dict[str, Any] = {"id": agent_id, "t": tenant_id}
    if version is not None:
        sql += " AND version = :v"
        params["v"] = version
    else:
        sql += " ORDER BY version DESC"
    row = conn.execute(text(sql + " LIMIT 1"), params).first()
    return None if row is None else SimpleNamespace(version=row.version, spec=row.spec)


WARNING_LOOP_AGENT_APPROVALS = "loop_agent_approvals_denied"


def _walk_with_paths(
    steps: tuple[Step, ...], prefix: str = "steps"
) -> Iterator[tuple[str, tuple[str, ...], Step]]:
    """Every step at every depth, depth first in spec order: (warning path, enclosing loop ids, step).
    A top-level step's path is `steps[<i>]` (AC.9's shape); a body step's is
    `steps[<i>].body.steps[<j>]`."""

    def walk(steps: tuple[Step, ...], prefix: str, loops: tuple[str, ...]):
        for i, step in enumerate(steps):
            where = f"{prefix}[{i}]"
            yield where, loops, step
            if isinstance(step, LOOP_STEP_TYPES):
                yield from walk(step.body.steps, f"{where}.body.steps", (*loops, step.id))

    return walk(steps, prefix, ())


def _ref_segments(path: str) -> tuple[str | None, str | None, str | None, list[str]]:
    """(step id, loop id, loop root, segments after the root) of a valid ref path."""
    match = REF_PATTERN.fullmatch(path)
    if match is None:
        return None, None, None, []
    rest = [seg for seg in (match.group("rest") or "").split(".") if seg]
    return match.group("step"), match.group("loop"), match.group("loop_root"), rest


def optional_input_ref_warnings(spec: WorkflowSpec) -> list[dict[str, str]]:
    """One warning per `input.<name>` ref or template placeholder in a step's input where `<name>` is
    not in the input schema's `required` list and the step is not guarded: a run that lacks the value
    fails with `input_ref_missing` when the step evaluates. Warnings, never a refusal; the Architect's
    publish card prints them.

    Only step `input` templates are checked (branch conditions tolerate unknown refs). A step is
    guarded, and not reported, when a branch case whose condition tests `exists input.<name>` (alone
    or inside `all`) leads straight to it (`next`) - the designed pattern for optional inputs. Schema
    `default`s do not count: the engine does not apply them at run time."""
    if not spec.input_schema:
        return []
    required = set(spec.input_schema.get("required", []))
    properties = spec.input_schema.get("properties", {})

    def exists_names(cond: Any) -> set[str]:
        op = getattr(cond, "op", None)
        if op == "exists":
            root, name, _ = parse_ref(cond.refs()[0]) if cond.refs() else (None, None, None)
            return {name} if root == "input" and name else set()
        names: set[str] = set()
        for part in getattr(cond, "all", None) or []:
            names |= exists_names(part)
        return names

    guarded: set[tuple[str, str]] = set()
    for _, _, step in _walk_with_paths(spec.steps):
        if step.type == "branch":
            for case in step.cases:
                for name in exists_names(case.when):
                    guarded.add((case.next, name))

    warnings: list[dict[str, str]] = []
    for where, _, step in _walk_with_paths(spec.steps):
        if step.type == "branch":
            continue
        seen: set[str] = set()
        for path in iter_refs(step):
            root, name, _ = parse_ref(path)
            if root != "input" or name is None or name in required or name in seen:
                continue
            if not isinstance(properties.get(name), dict) or (step.id, name) in guarded:
                continue
            seen.add(name)
            warnings.append({
                "code": "optional_input_ref_unguarded",
                "path": where,
                "message": f"step '{step.id}': reads input.{name}, which is optional; a run without it fails with "
                f"input_ref_missing. Make it required, or branch on `exists input.{name}` before this step "
                "(schema defaults are not applied at run time)",
            })
    return warnings


def output_ref_checks(
    conn: Connection, spec: WorkflowSpec, tenant_id: str
) -> tuple[list[str], list[dict[str, str]]]:
    """(problems, warnings) for `$ref`s into agent step outputs (see the module docstring), at every
    depth. A `loop.<L>.item.<path>` ref of a foreach whose `items` lists an agent step's output (or
    an enclosing foreach's item) is checked as `<items path>.0.<path>` in that agent's schema. Steps
    whose agent or version does not resolve are left to reference_problems."""
    walked = list(_walk_with_paths(spec.steps))
    agent_steps = {s.id: s for _, _, s in walked if isinstance(s, AgentStep)}
    foreach_steps = {s.id: s for _, _, s in walked if isinstance(s, ForeachStep)}
    schemas: dict[str, tuple[bool, dict[str, Any] | None] | None] = {}

    def target(step_id: str) -> tuple[bool, dict[str, Any] | None] | None:
        """(pinned, output schema) of agent step `step_id`; None when its version does not resolve."""
        if step_id not in schemas:
            step = agent_steps[step_id]
            row = _agent_version(conn, tenant_id, str(step.agent_id), step.version)
            schemas[step_id] = None if row is None else (step.version is not None, output_schema_of(row.spec))
        return schemas[step_id]

    def resolve(path: str, hops: int = 0) -> tuple[str, list[str], str, list[tuple[int, str, str]]] | None:
        """(agent step id, segments in its output, via note, item steps) a field ref reads, None when
        it does not read an agent step's output. Follows `loop.<L>.item` through the foreach's
        `items` ref, which adds the segment `0` (an array's items); each item step is (index of
        that `0` in segments, foreach id, items ref), outermost first."""
        step_id, loop_id, loop_root, rest = _ref_segments(path)
        if step_id is not None:
            return (step_id, rest, "", []) if step_id in agent_steps else None
        if loop_root != "item" or loop_id not in foreach_steps or hops > len(foreach_steps):
            return None
        items_ref = foreach_steps[loop_id].items[REF_KEY]
        base = resolve(items_ref, hops + 1)
        if base is None:
            return None
        agent, prefix, _, item_steps = base
        return (
            agent,
            [*prefix, "0", *rest],
            f" (an item of foreach '{loop_id}' over '{items_ref}')",
            [*item_steps, (len(prefix), loop_id, items_ref)],
        )

    def items_problem(schema: dict[str, Any], segments: list[str], item_steps: list[tuple[int, str, str]]):
        """(skip, problem) for the foreach lists a `loop.<L>.item` ref goes through: skip when an
        `items` path itself cannot exist (its own ref reports that); a blocking problem, worded
        without the internal `0` segment, when the listed value cannot be a list."""
        for at, loop_id, items_ref in item_steps:
            if (outer := output_ref_problem(schema, segments[:at])) is not None and outer.blocking:
                return True, None
            inner = output_ref_problem(schema, segments[: at + 1])
            if inner is not None and inner.blocking:
                return False, RefProblem(True, f"the items of foreach '{loop_id}' ('{items_ref}') are not a list")
        return False, None

    problems: list[str] = []
    warnings: list[dict[str, str]] = []
    for where, _, step in walked:
        for path in dict.fromkeys(iter_refs(step) + loop_exit_refs(step)):
            if not _ref_segments(path)[3]:
                continue  # the whole output (or the whole item)
            resolved = resolve(path)
            if resolved is None:
                continue
            ref_step, segments, via, item_steps = resolved
            found = target(ref_step)
            if found is None:
                continue
            pinned, schema = found
            if schema is None:
                version_note = "" if pinned else " (not pinned: its latest version)"
                warnings.append({
                    "code": WARNING_TEXT_OUTPUT_REF if pinned else WARNING_UNPINNED_OUTPUT_REF,
                    "path": where,
                    "message": (
                        f"step '{step.id}': $ref '{path}'{via} reads a field, but agent step '{ref_step}'"
                        f"{version_note} outputs text (no structured output), so it does not resolve"
                    ),
                })
                continue
            skip, problem = items_problem(schema, segments, item_steps)
            if skip:
                continue
            problem = problem or output_ref_problem(schema, segments)
            if not pinned:
                # Always: the version is resolved when a run reaches the step, so a later agent
                # version can rename the field (the branch then logs `unresolved_refs`).
                detail = (
                    f"it does not match the latest version's output schema: {problem.message}"
                    if problem is not None else "it matches the latest version's output schema today"
                )
                warnings.append({
                    "code": WARNING_UNPINNED_OUTPUT_REF,
                    "path": where,
                    "message": (
                        f"step '{step.id}': $ref '{path}'{via} reads the output of agent step '{ref_step}', "
                        f"which is not pinned to a version; {detail}. Pin the version to check it at publish"
                    ),
                })
            elif problem is None:
                continue
            elif problem.blocking:
                problems.append(
                    f"step '{step.id}': $ref '{path}'{via} does not match the output schema of agent step "
                    f"'{ref_step}': {problem.message}"
                )
            else:
                warnings.append({
                    "code": WARNING_UNLISTED_OUTPUT_FIELD,
                    "path": where,
                    "message": f"step '{step.id}': $ref '{path}'{via} into agent step '{ref_step}': {problem.message}",
                })
    return problems, warnings


def loop_agent_approval_warnings(conn: Connection, spec: WorkflowSpec, tenant_id: str) -> list[dict[str, str]]:
    """D8a: a pinned agent step inside a loop body whose version has an approval policy runs with
    tool approvals denied, so publish warns (not 422: an unpinned agent can gain a policy after
    publish, so a publish-time refusal could not be complete). Unresolved versions are left to
    reference_problems."""
    warnings: list[dict[str, str]] = []
    for where, loops, step in _walk_with_paths(spec.steps):
        if not loops or not isinstance(step, AgentStep) or step.version is None:
            continue
        row = _agent_version(conn, tenant_id, str(step.agent_id), step.version)
        approvals = (row.spec or {}).get("approvals") if row is not None else None
        if not isinstance(approvals, dict) or not approvals.get("tools"):
            continue
        tools = ", ".join(f"'{t}'" for t in approvals["tools"])
        warnings.append({
            "code": WARNING_LOOP_AGENT_APPROVALS,
            "path": where,
            "message": (
                f"step '{step.id}': agent '{step.agent_id}' version {step.version} requires approval for "
                f"{tools}, but tool approvals are not available inside loops (loop '{loops[-1]}'), so "
                "those tool calls are denied and the model reads the denial"
            ),
        })
    return warnings


def judge_cost_cap_warnings(spec: WorkflowSpec, today: date | None = None) -> list[dict[str, str]]:
    """With `limits.max_cost_usd`, one `cost_cap_unpriced_model` warning per `llm_judge` evaluator
    (at any depth) whose model's requests count as $0 toward the cap (no price, a $0 price, or no
    usable price file): the run tree's cost then misses those judge calls, so the cap may not stop
    the run. The lookup and the reason are the agent publish warning's (cost_cap_zero_reason).
    `path` is the step's path plus `.evaluators[<k>]`. A warning, never a 422."""
    if spec.limits is None or spec.limits.max_cost_usd is None:
        return []
    day = today or datetime.now(timezone.utc).date()
    warnings: list[dict[str, str]] = []
    for where, _, step in _walk_with_paths(spec.steps):
        if not isinstance(step, EvaluateStep):
            continue
        for k, evaluator in enumerate(step.evaluators):
            if evaluator.kind != "llm_judge":
                continue
            reason = cost_cap_zero_reason(evaluator.model.provider, evaluator.model.name, day)
            if reason is None:
                continue
            warnings.append({
                "code": WARNING_COST_CAP_UNPRICED,
                "path": f"{where}.evaluators[{k}]",
                "message": (
                    f"step '{step.id}': evaluators.{k} (llm_judge): {reason} toward limits.max_cost_usd, "
                    "so the cost limit may not stop the run"
                ),
            })
    return warnings


def agent_step_cost_cap_warnings(conn: Connection, spec: WorkflowSpec, tenant_id: str,
                                 today: date | None = None) -> list[dict[str, str]]:
    """With `limits.max_cost_usd`, one `cost_cap_unpriced_model` warning per model of an agent
    step's agent (primary, then fallbacks; the pinned version, else the latest one, at any depth)
    whose requests count as $0: a child agent run's cost counts in the run tree's cost, so a $0
    model escapes the workflow's cap the same way an unpriced judge does. The reason is the agent
    publish warning's (cost_cap_zero_reason). `path` is the step's path. Unresolved agents and
    unreadable agent specs are left to reference_problems. A warning, never a 422."""
    if spec.limits is None or spec.limits.max_cost_usd is None:
        return []
    day = today or datetime.now(timezone.utc).date()
    warnings: list[dict[str, str]] = []
    for where, _, step in _walk_with_paths(spec.steps):
        if not isinstance(step, AgentStep):
            continue
        row = _agent_version(conn, tenant_id, str(step.agent_id), step.version)
        if row is None:
            continue
        try:
            agent = AgentSpec.model_validate(row.spec or {})
        except ValidationError:
            continue
        chain = [("model", agent.model)] + [(f"fallback_models[{i}]", m) for i, m in enumerate(agent.fallback_models)]
        for chain_path, model in chain:
            reason = cost_cap_zero_reason(model.provider, model.name, day)
            if reason is None:
                continue
            warnings.append({
                "code": WARNING_COST_CAP_UNPRICED,
                "path": where,
                "message": (
                    f"step '{step.id}': agent '{step.agent_id}' version {row.version} {chain_path}: {reason} "
                    "toward limits.max_cost_usd, so the cost limit may not stop the run"
                ),
            })
    return warnings



WARNING_UNSAFE_TOOL = "unsafe_tool"


def unsafe_tool_warnings(spec: WorkflowSpec) -> list[dict[str, str]]:
    """One `unsafe_tool` warning per tool step (at every depth) that uses an unsafe tool: no one approves it at run
    time, so the person publishing is told."""
    return [
        {
            "code": WARNING_UNSAFE_TOOL, "path": where,
            "message": (
                f"step '{step.id}': tool '{step.tool_id}' reaches operator-listed internal hosts, over http in "
                "plaintext (credentials included), and runs without approval; review the URL and the secrets"
            ),
        }
        for where, _, step in _walk_with_paths(spec.steps)
        if isinstance(step, ToolStep) and step.tool_id in UNSAFE_TOOL_IDS
    ]


WARNING_MCP_SIDE_EFFECT = "mcp_side_effect_tool"


def mcp_side_effect_warnings(spec: WorkflowSpec) -> list[dict[str, str]]:
    """One `mcp_side_effect_tool` warning per `mcp_tool` step of a published spec whose tool does not declare itself
    read-only: it runs with no approval of each call, so the person publishing is told."""
    return [
        {
            "code": WARNING_MCP_SIDE_EFFECT, "path": where,
            "message": (
                f"step '{step.id}': tool '{step.tool}' of MCP server '{step.server}' is not read-only and runs without "
                "approval of each call; put an approval step before it if a person should decide"
            ),
        }
        for where, _, step in _walk_with_paths(spec.steps)
        if isinstance(step, McpToolStep) and (step.pin is None or not step.pin.read_only)
    ]


WARNING_ATPROTO_PUT_WITHOUT_READ = "atproto_put_without_read"
_HTTP_TOOL_IDS = frozenset({"http.request"}) | UNSAFE_TOOL_IDS
_ATPROTO_GET_RECORD = "/xrpc/com.atproto.repo.getRecord"
_ATPROTO_PUT_RECORD = "/xrpc/com.atproto.repo.putRecord"


def _calls_xrpc(step: Step, method_path: str) -> bool:
    """Whether `step` is an HTTP tool step whose `url` or `path` (a literal or a `$template`) ends in `method_path`.
    One that is a `$ref` is only known at run time and matches nothing."""
    if not isinstance(step, ToolStep) or step.tool_id not in _HTTP_TOOL_IDS:
        return False
    url = step.input.get("url", step.input.get("path"))
    if is_template(url):
        url = url[TEMPLATE_KEY]
    if not isinstance(url, str):
        return False
    return url.split("?", 1)[0].split("#", 1)[0].rstrip("/").endswith(method_path)


def _body_has_swap_record(step: ToolStep) -> bool:
    """Whether the step itself shows `swapRecord` at the top of its body (`json`, or the text of `body`)."""
    for field in ("json", "body"):
        value = step.input.get(field)
        if is_template(value):
            value = value[TEMPLATE_KEY]
        if isinstance(value, dict) and "swapRecord" in value:
            return True
        if isinstance(value, str) and '"swapRecord"' in value:
            return True
    return False


def _steps_after(by_id: dict[str, Step]) -> dict[str, set[str]]:
    """For each step of one graph, the steps that can run after it. A parallel branch's steps all run before the
    join, whether or not they name it as `next`."""
    direct = {step_id: set(step_targets(step)) for step_id, step in by_id.items()}

    def reach(roots: set[str], stop: str | None = None) -> set[str]:
        seen: set[str] = set()
        todo = [r for r in roots if r != stop]
        while todo:
            node = todo.pop()
            if node not in seen:
                seen.add(node)
                todo.extend(t for t in direct[node] if t != stop)
        return seen

    for step in by_id.values():
        if step.type == "parallel":
            for node in reach(set(step.branches), stop=step.join):
                direct[node].add(step.join)
    return {step_id: reach(targets) for step_id, targets in direct.items()}


def atproto_put_without_read_warnings(spec: WorkflowSpec) -> list[dict[str, str]]:
    """One `atproto_put_without_read` warning per HTTP step (at every depth) that calls
    `com.atproto.repo.putRecord` with no step before it that calls `getRecord`, or with no `swapRecord` in its body.
    putRecord replaces the whole record, so what is not sent again is lost. A warning, never a refusal."""
    warnings: list[dict[str, str]] = []

    def walk(steps: tuple[Step, ...], prefix: str, read_before: bool) -> None:
        by_id = {step.id: step for step in steps}
        after = _steps_after(by_id)
        reads = {
            step.id for step in steps
            if any(_calls_xrpc(inner, _ATPROTO_GET_RECORD) for _, inner in walk_steps((step,)))
        }
        for i, step in enumerate(steps):
            where = f"{prefix}[{i}]"
            read = read_before or any(step.id in after[earlier] for earlier in reads)
            if isinstance(step, LOOP_STEP_TYPES):
                walk(step.body.steps, f"{where}.body.steps", read)
            if not _calls_xrpc(step, _ATPROTO_PUT_RECORD):
                continue
            problems = [] if read else ["no earlier step reads the record with com.atproto.repo.getRecord"]
            if not _body_has_swap_record(step):
                problems.append("its body has no swapRecord")
            if problems:
                warnings.append({
                    "code": WARNING_ATPROTO_PUT_WITHOUT_READ,
                    "path": where,
                    "message": (
                        f"step '{step.id}': com.atproto.repo.putRecord replaces the whole record, so every field not "
                        f"sent again is lost, and {' and '.join(problems)}. Read the record first, keep its fields, "
                        "change only what is meant to change, and send swapRecord with the cid just read"
                    ),
                })

    walk(spec.steps, "steps", False)
    return warnings


WARNING_STEP_ID_CONVENTION = "step_id_convention"
STEP_ID_MAX_LENGTH = 40
_GATE_SUFFIX = "_gate"
_RETURN_PREFIX = "ret_"
_GATE_TOKENS = frozenset({"gate"})
_RETURN_TOKENS = frozenset({"ret", "r", "return"})


def _trim_id(name: str, limit: int = STEP_ID_MAX_LENGTH) -> str:
    """`name` cut to `limit` characters at an underscore when one is close enough."""
    if len(name) <= limit:
        return name
    cut = name[:limit]
    head = cut.rsplit("_", 1)[0]
    return head if len(head) >= limit // 2 else cut.rstrip("_")


def _stem(step_id: str, tokens: frozenset[str]) -> list[str]:
    """The id's underscore-separated words with the convention's marker words removed from both ends."""
    parts = step_id.split("_")
    while parts and parts[0] in tokens:
        parts.pop(0)
    while parts and parts[-1] in tokens:
        parts.pop()
    return [p for p in parts if p]


def suggested_step_id(step: Step) -> str | None:
    """The convention's name for a step whose id breaks it, or None when the id conforms: branch steps
    `<subject>_gate`, workflow.return tool steps `ret_<reason>`, every step at most 40 characters."""
    step_id = step.id
    if step.type == "branch":
        if step_id.endswith(_GATE_SUFFIX) and len(step_id) > len(_GATE_SUFFIX) and len(step_id) <= STEP_ID_MAX_LENGTH:
            return None
        stem = "_".join(_stem(step_id, _GATE_TOKENS)) or "check"
        return _trim_id(stem, STEP_ID_MAX_LENGTH - len(_GATE_SUFFIX)) + _GATE_SUFFIX
    if isinstance(step, ToolStep) and step.tool_id == "workflow.return":
        if step_id.startswith(_RETURN_PREFIX) and len(step_id) > len(_RETURN_PREFIX) and len(step_id) <= STEP_ID_MAX_LENGTH:
            return None
        stem = "_".join(_stem(step_id, _RETURN_TOKENS)) or "done"
        return _RETURN_PREFIX + _trim_id(stem, STEP_ID_MAX_LENGTH - len(_RETURN_PREFIX))
    if len(step_id) > STEP_ID_MAX_LENGTH:
        return _trim_id(step_id)
    return None


def step_id_convention_warnings(spec: WorkflowSpec) -> list[dict[str, str]]:
    """One `step_id_convention` warning per step id (at every depth, loop bodies included) that breaks
    the naming convention, with the suggested name. A warning, never a 422: existing workflows keep
    publishing. `path` is the step's path."""
    warnings: list[dict[str, str]] = []
    for where, _, step in _walk_with_paths(spec.steps):
        suggestion = suggested_step_id(step)
        if suggestion is None:
            continue
        if step.type == "branch":
            rule = "a branch step is named <subject>_gate"
        elif isinstance(step, ToolStep) and step.tool_id == "workflow.return":
            rule = "a workflow.return step is named ret_<reason>"
        else:
            rule = f"a step id is at most {STEP_ID_MAX_LENGTH} characters"
        warnings.append({
            "code": WARNING_STEP_ID_CONVENTION,
            "path": where,
            "message": f"step '{step.id}': {rule}; suggested name '{suggestion}'",
        })
    return warnings
