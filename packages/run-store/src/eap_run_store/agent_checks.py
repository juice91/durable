"""Agent publish-time policy and warnings, shared by the API's publish, restore and draft-run routes
and by the Architect's gated tools (one implementation; see eap_run_store.definitions).

Moved verbatim from eap_api.routes: the checks raise `DefinitionError` subclasses, which the API
renders as the same status codes and bodies it always did (a handler in eap_api.app), and which a
tool turns into a model-visible error. They take a SQLAlchemy `Connection` (a Session's
`connection()` or an engine's), never a Session.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import Connection

from eap_pricing import (
    OVERRIDE_ONLY_PROVIDERS,
    PRICE_UNPRICED,
    PRICE_ZERO,
    InvalidPriceFile,
    load_overrides,
    price_known,
)
from eap_processors import processor_errors
from eap_run_store.definition_errors import DefinitionError, DefinitionUnavailable, refuse
from eap_run_store.knowledge import KnowledgeStore
from eap_run_store.kb_sources import ConnectionStore
from eap_run_store.secrets import SecretStore
from eap_run_store.shared_memory import SharedMemoryStore
from eap_run_store.sub_workflows import tool_workflow_specs
from eap_connections import STEP_MODES
from eap_schemas import AgentSpec, canonical_spec_hash, reserved_tool_name_conflicts
from eap_schemas.agent_messages import ASK_PARENT_TOOL_NAME, MESSAGING_TOOL_NAMES
from eap_schemas.agent_tools import (
    AGENT_TOOL_AGENT_ARCHIVED,
    AGENT_TOOL_CYCLE,
    AGENT_TOOL_NAME_CONFLICT,
    AGENT_TOOL_NOT_PUBLISHED,
    AGENT_TOOL_UNKNOWN_AGENT,
    AGENT_TOOL_VERSION_NOT_FOUND,
    LATEST,
    agent_tool_default_name,
)
from eap_schemas.mcp import mcp_tool_name
from eap_schemas.embedding_policy import EmbeddingModelNotAllowed, EmbeddingModelPolicy
from eap_schemas.model_settings_support import unsupported_settings
from eap_schemas.models_policy import ModelPolicy
from eap_schemas.permissions import grant_uses, secret_warnings
from eap_schemas.processors import processor_models
from eap_schemas.request_context import placeholder_errors
from eap_schemas.secrets import secret_names
from eap_schemas.tool_calling import TOOL_CALLING_MODELS_ENV, spec_tool_uses, tool_calling_support
from eap_schemas.tools import WORKFLOW_STEP_ONLY_TOOL_IDS, workflow_step_only_message
from eap_schemas.tools import (
    HIDDEN_TOOL_DECLARATIONS,
    RESERVED_TOOL_NAMES,
    builtin_tool_name,
    unavailable_tool_ids,
    unavailable_tool_message,
)
from eap_schemas.workflow_tools import (
    WORKFLOW_TOOL_ARCHIVED,
    WORKFLOW_TOOL_INPUT_SCHEMA,
    WORKFLOW_TOOL_NAME_CONFLICT,
    WORKFLOW_TOOL_NOT_PUBLISHED,
    WORKFLOW_TOOL_UNKNOWN_WORKFLOW,
    WORKFLOW_TOOL_VERSION_NOT_FOUND,
    tool_parameters_schema,
    workflow_tool_default_name,
)

log = logging.getLogger("eap_api")


def _check_mcp_servers(conn: Connection, tenant_id: str, spec: AgentSpec) -> None:
    """Every MCP tool must name an enabled MCP server of this tenant (422 naming the first that
    does not). Another tenant's server is reported exactly like an unknown one. Whether the tool
    exists on the server is checked by the worker at run time, since the server can change."""
    names = list(dict.fromkeys(ref.server for ref in spec.mcp_tools))
    if not names:
        return
    enabled = {
        r.name: r.enabled
        for r in conn.execute(
            text("SELECT name, enabled FROM mcp_servers WHERE tenant_id = :t AND name = ANY(:names)"),
            {"t": tenant_id, "names": names},
        )
    }
    for name in names:
        if name not in enabled:
            raise refuse(status_code=422, detail=f"MCP server '{name}' is not registered in this tenant")
        if not enabled[name]:
            raise refuse(status_code=422, detail=f"MCP server '{name}' is disabled")


def check_publishable(
    conn: Connection, tenant_id: str, spec: AgentSpec, *, draft_run: bool = False, agent_id: str | None = None
) -> None:
    """Publish-time policy, applied by publish and by restore (a restore is re-validated under
    today's policy, not the one in force when the source version was published), and by a draft
    test run (`draft_run`, run_options._draft_target). 422 on the first failure.

    A draft run skips only the knowledge base and shared memory store checks: a draft whose knowledge bases were
    deleted (DELETE /knowledge-bases/{id} lists draft references and needs force=true) runs like a
    published version that attaches one, and its retrieve tool answers "The attached knowledge bases
    no longer exist." The worker resolves knowledge bases within the run's tenant only, so an id of
    another tenant still finds nothing. It skips the agent tool checks too (the worker re-checks each
    call and its depth cap bounds any chain). `agent_id` is the agent being published or restored, for
    the cycle check."""
    _check_memory_features(spec)

    policy = ModelPolicy.from_env()
    # Model governance: only allowlisted models (EAP_ALLOWED_MODELS) can be published. The worker
    # re-checks before every model call, since the policy can change after publish.
    if not policy.allows(spec.model.provider, spec.model.name):
        raise refuse(
            status_code=422,
            detail=(
                f"model '{spec.model.provider}:{spec.model.name}' is not allowed on this platform "
                "(not in the EAP_ALLOWED_MODELS allowlist)"
            ),
        )

    # Current Anthropic models (Claude Opus 5.5 and later) reject sampling parameters with a 400, and
    # a provider can lack a setting altogether (Anthropic: penalties and seed; OpenAI: top_k), so a
    # spec that sets one would fail on every run: refuse it at publish instead.
    for name in unsupported_settings(spec.model.provider, spec.model_settings):
        raise refuse(status_code=422, detail=_primary_setting_refusal(spec.model, name))

    _check_fallback_models(policy, spec)

    # Processors that call a model (moderation) are governed by the same allowlist.
    for ref in processor_models(spec.input_processors + spec.output_processors):
        if not policy.allows(ref.provider, ref.name):
            raise refuse(
                status_code=422,
                detail=(
                    f"processor model '{ref.provider}:{ref.name}' is not allowed on this platform "
                    "(not in the EAP_ALLOWED_MODELS allowlist)"
                ),
            )

    # Memory's model calls (the observational memory observer, RM.13) are governed by the same chat
    # allowlist; the worker re-checks it at call time and records a memory_observe_failed event.
    if spec.memory is not None:
        for ref in spec.memory.chat_models():
            if not policy.allows(ref.provider, ref.name):
                raise refuse(
                    status_code=422,
                    detail=(
                        f"observer model '{ref.provider}:{ref.name}' is not allowed on this platform "
                        "(not in the EAP_ALLOWED_MODELS allowlist)"
                    ),
                )

    # Regex blocklist patterns must compile with RE2 (no backreferences or lookarounds, bounded
    # size, not matching empty text); eap_schemas only bounds their count and length.
    processor_problems = processor_errors(
        spec.input_processors, spec.step_processors, spec.stream_processors, spec.output_processors
    )
    if processor_problems:
        raise refuse(status_code=422, detail=processor_problems[0])

    # {{context.<name>}} placeholders must be well formed and name a declared context field.
    errors = placeholder_errors(spec.instructions, spec.context_fields)
    if errors:
        raise refuse(status_code=422, detail=f"instructions: {errors[0]}")

    _check_mcp_servers(conn, tenant_id, spec)
    _check_platform_tools(spec)
    if not draft_run:
        _check_knowledge_bases(conn, tenant_id, spec)
        _check_shared_memory(conn, tenant_id, spec)
        check_agent_tools(conn, tenant_id, spec, agent_id)
        check_workflow_tools(conn, tenant_id, spec)


def _agent_tool_problem(status_code: int, code: str, detail: str):
    return refuse(status_code=status_code, detail=detail, code=code)


def _latest_version_number(conn: Connection, tenant_id: str, agent_id: str) -> int | None:
    return conn.execute(
        text("SELECT max(version) FROM agent_versions WHERE tenant_id = :t AND agent_id = :a"),
        {"t": tenant_id, "a": agent_id},
    ).scalar()


def _version_spec(conn: Connection, tenant_id: str, agent_id: str, version: int) -> dict[str, Any] | None:
    row = conn.execute(
        text("SELECT spec FROM agent_versions WHERE tenant_id = :t AND agent_id = :a AND version = :v"),
        {"t": tenant_id, "a": agent_id, "v": version},
    ).first()
    return row[0] if row is not None else None


def check_agent_tools(conn: Connection, tenant_id: str, spec: AgentSpec, agent_id: str | None) -> None:
    """Agents as tools (eap_schemas.agent_tools), decided statically at publish and restore. 422 with a
    stable `code`, naming the first problem:

    - `agent_tool_unknown_agent`: the target is not an agent of this tenant (another tenant's is reported
      exactly like an unknown one);
    - `agent_tool_agent_archived`, `agent_tool_not_published` (no version yet),
      `agent_tool_version_not_found` (a pinned version that does not exist);
    - `agent_tool_name_conflict`: two refs, or a ref and a built-in, MCP or platform tool, share the
      model-facing name (the derived name is the target's, so only publish knows it);
    - `agent_tool_cycle`: this agent is reachable from one of its own refs over the published graph
      (every ref to `latest` follows the target's newest version, every pinned ref that version; a ref
      that reaches THIS agent at `latest` will run the version being published). The runtime depth cap
      (EAP_AGENT_TOOL_MAX_DEPTH) still bounds a cycle that a later publish creates."""
    refs = spec.agent_tools
    if not refs:
        return
    ids = [ref.agent_id for ref in refs]
    rows = {
        r.id: r
        for r in conn.execute(
            text("SELECT id, name, archived FROM agents WHERE tenant_id = :t AND id = ANY(:ids)"),
            {"t": tenant_id, "ids": ids},
        )
    }
    taken = {builtin_tool_name(tool_id): tool_id for tool_id in spec.tools}
    taken.update({mcp_tool_name(r.server, r.tool): f"{r.server}/{r.tool}" for r in spec.mcp_tools})
    taken.update({name: name for name in RESERVED_TOOL_NAMES})
    taken[ASK_PARENT_TOOL_NAME] = ASK_PARENT_TOOL_NAME  # any child run may be offered it
    if spec.has_background_agents():
        taken.update({name: name for name in MESSAGING_TOOL_NAMES})
    seen: dict[str, str] = {}
    for ref in refs:
        row = rows.get(ref.agent_id)
        if row is None:
            raise _agent_tool_problem(
                422, AGENT_TOOL_UNKNOWN_AGENT, f"agent tool: agent {ref.agent_id} does not exist in this tenant"
            )
        if row.archived:
            raise _agent_tool_problem(
                422, AGENT_TOOL_AGENT_ARCHIVED, f"agent tool: agent '{row.name}' is archived; unarchive it or remove the tool"
            )
        latest = _latest_version_number(conn, tenant_id, ref.agent_id)
        if latest is None:
            raise _agent_tool_problem(
                422, AGENT_TOOL_NOT_PUBLISHED, f"agent tool: agent '{row.name}' has no published version"
            )
        if ref.version != LATEST and _version_spec(conn, tenant_id, ref.agent_id, ref.version) is None:
            raise _agent_tool_problem(
                422, AGENT_TOOL_VERSION_NOT_FOUND, f"agent tool: agent '{row.name}' has no version {ref.version}"
            )
        name = ref.name or agent_tool_default_name(row.name, ref.agent_id)
        if name in taken or name in seen:
            other = taken.get(name) or seen[name]
            raise _agent_tool_problem(
                422, AGENT_TOOL_NAME_CONFLICT,
                f"agent tool name '{name}' (agent '{row.name}') is already used by '{other}'; set a different name",
            )
        seen[name] = ref.agent_id
    if agent_id is not None:
        _check_agent_tool_cycle(conn, tenant_id, spec, str(agent_id), {r.id: r.name for r in rows.values()})


def check_workflow_tools(conn: Connection, tenant_id: str, spec: AgentSpec) -> None:
    """Workflows as tools (eap_schemas.workflow_tools), decided statically at publish and restore. 422 with a stable
    `code`, naming the first problem:

    - `workflow_tool_unknown_workflow`: the target is not a workflow of this tenant (another tenant's reads the same);
    - `workflow_tool_workflow_archived`, `workflow_tool_not_published`, `workflow_tool_version_not_found`;
    - `workflow_tool_input_schema`: the version's input schema is not an object, so it cannot be the tool's parameters;
    - `workflow_tool_name_conflict`: the model-facing name is taken by another tool of the spec.

    A recursion through a workflow's agent steps is bounded by the nesting depth cap at run time, not here."""
    refs = spec.workflow_tools
    if not refs:
        return
    rows = {
        r.id: r
        for r in conn.execute(
            text("SELECT id, name, archived FROM workflows WHERE tenant_id = :t AND id = ANY(:ids)"),
            {"t": tenant_id, "ids": [ref.workflow_id for ref in refs]},
        )
    }
    taken = _taken_tool_names(conn, tenant_id, spec)
    for ref in refs:
        row = rows.get(ref.workflow_id)
        if row is None:
            raise _agent_tool_problem(
                422, WORKFLOW_TOOL_UNKNOWN_WORKFLOW,
                f"workflow tool: workflow {ref.workflow_id} does not exist in this tenant",
            )
        if row.archived:
            raise _agent_tool_problem(
                422, WORKFLOW_TOOL_ARCHIVED,
                f"workflow tool: workflow '{row.name}' is archived; unarchive it or remove the tool",
            )
        version = None if ref.version == LATEST else ref.version
        found = _workflow_version_spec(conn, tenant_id, ref.workflow_id, version)
        if found is None:
            if version is None:
                raise _agent_tool_problem(
                    422, WORKFLOW_TOOL_NOT_PUBLISHED, f"workflow tool: workflow '{row.name}' has no published version"
                )
            raise _agent_tool_problem(
                422, WORKFLOW_TOOL_VERSION_NOT_FOUND, f"workflow tool: workflow '{row.name}' has no version {version}"
            )
        if tool_parameters_schema(found.get("input_schema", {})) is None:
            raise _agent_tool_problem(
                422, WORKFLOW_TOOL_INPUT_SCHEMA,
                f"workflow tool: the input schema of workflow '{row.name}' is not an object, "
                "so it cannot be a tool's parameters",
            )
        name = ref.name or workflow_tool_default_name(row.name, ref.workflow_id)
        if name in taken:
            raise _agent_tool_problem(
                422, WORKFLOW_TOOL_NAME_CONFLICT,
                f"workflow tool name '{name}' (workflow '{row.name}') is already used by '{taken[name]}'; "
                "set a different name",
            )
        taken[name] = ref.workflow_id


def _workflow_version_spec(
    conn: Connection, tenant_id: str, workflow_id: str, version: int | None
) -> dict[str, Any] | None:
    """The spec of the workflow's published `version`, or of its latest one for None."""
    params: dict[str, Any] = {"t": tenant_id, "w": workflow_id}
    sql = "SELECT spec FROM workflow_versions WHERE tenant_id = :t AND workflow_id = :w"
    if version is None:
        sql += " ORDER BY version DESC LIMIT 1"
    else:
        sql += " AND version = :v"
        params["v"] = version
    row = conn.execute(text(sql), params).first()
    return row[0] if row is not None else None


def _taken_tool_names(conn: Connection, tenant_id: str, spec: AgentSpec) -> dict[str, str]:
    """Model-facing names the spec already uses (built-in, MCP, reserved and agent tools) -> what uses them."""
    taken = {builtin_tool_name(tool_id): tool_id for tool_id in spec.tools}
    taken.update({mcp_tool_name(r.server, r.tool): f"{r.server}/{r.tool}" for r in spec.mcp_tools})
    taken.update({name: name for name in RESERVED_TOOL_NAMES})
    if spec.has_background_agents():
        taken.update({name: name for name in MESSAGING_TOOL_NAMES})
    if spec.agent_tools:
        names = {
            r.id: r.name
            for r in conn.execute(
                text("SELECT id, name FROM agents WHERE tenant_id = :t AND id = ANY(:ids)"),
                {"t": tenant_id, "ids": [r.agent_id for r in spec.agent_tools]},
            )
        }
        for r in spec.agent_tools:
            taken[r.name or agent_tool_default_name(names.get(r.agent_id), r.agent_id)] = r.agent_id
    return taken


def _check_agent_tool_cycle(
    conn: Connection, tenant_id: str, spec: AgentSpec, agent_id: str, names: dict[str, str]
) -> None:
    """Depth first over the published graph from the new spec's refs; reaching `agent_id` through a
    `latest` ref is a cycle. Each (agent, resolved version) is expanded once."""
    own_name = spec.name

    def label(a: str) -> str:
        return names.get(a) or (own_name if a == agent_id else a)

    expanded: set[tuple[str, int]] = set()

    def walk(refs: Any, path: list[str]) -> None:
        for ref in refs:
            target = str(ref["agent_id"] if isinstance(ref, dict) else ref.agent_id)
            version = ref.get("version", LATEST) if isinstance(ref, dict) else ref.version
            if version == LATEST:
                if target == agent_id:
                    chain = " → ".join([*path, label(target)])
                    raise _agent_tool_problem(
                        422, AGENT_TOOL_CYCLE, f"agent tool cycle: {chain} (this publish would make it a loop)"
                    )
                resolved = _latest_version_number(conn, tenant_id, target)
            else:
                resolved = int(version)
            if resolved is None or (target, resolved) in expanded:
                continue
            expanded.add((target, resolved))
            sub = _version_spec(conn, tenant_id, target, resolved)
            if sub is None:
                continue
            walk(sub.get("agent_tools") or (), [*path, label(target)])

    walk(spec.agent_tools, [label(agent_id)])


def _check_fallback_models(policy: ModelPolicy, spec: AgentSpec) -> None:
    """Every fallback model passes the chat allowlist (EAP_ALLOWED_MODELS), and the Anthropic
    temperature rule covers the whole chain: a fallback answers with the spec's model settings.
    AgentSpec already checks that fallbacks are distinct and none is the primary model. The worker
    re-checks the allowlist at run start and in the resolver. 422 naming `fallback_models[i]`."""
    for i, ref in enumerate(spec.fallback_models):
        if not policy.allows(ref.provider, ref.name):
            raise refuse(
                status_code=422,
                detail=(
                    f"fallback_models[{i}]: model '{ref.provider}:{ref.name}' is not allowed on this platform "
                    "(not in the EAP_ALLOWED_MODELS allowlist)"
                ),
            )
        for name in unsupported_settings(ref.provider, spec.model_settings):
            raise refuse(status_code=422, detail=_fallback_setting_refusal(i, ref, name))


def _primary_setting_refusal(ref: Any, name: str) -> str:
    return (
        f"model '{ref.provider}:{ref.name}' does not accept a {name} "
        f"setting; remove {name} from the agent's model settings"
    )


def _fallback_setting_refusal(i: int, ref: Any, name: str) -> str:
    return (
        f"fallback_models[{i}]: model '{ref.provider}:{ref.name}' does not accept a {name} "
        f"setting; remove model_settings.{name} or this fallback model"
    )


PUBLISH_WOULD_BE_REFUSED = "Publishing would be refused: "


@dataclass(frozen=True)
class PublishProblem:
    """One reason a publish of a draft would be refused now; `setting` names the model setting at fault, if one is."""

    message: str
    setting: str | None = None

    def warning(self, fix: str) -> str:
        return f"{PUBLISH_WOULD_BE_REFUSED}{self.message}. Fix: {fix}"


def model_setting_problems(spec: AgentSpec) -> list[PublishProblem]:
    """Every model setting of `spec` that its model or a fallback model does not accept."""
    problems = [
        PublishProblem(_primary_setting_refusal(spec.model, name), name)
        for name in unsupported_settings(spec.model.provider, spec.model_settings)
    ]
    problems += [
        PublishProblem(_fallback_setting_refusal(i, ref, name), name)
        for i, ref in enumerate(spec.fallback_models)
        for name in unsupported_settings(ref.provider, spec.model_settings)
    ]
    return problems


def publish_problems(
    conn: Connection, tenant_id: str, spec: AgentSpec, *, agent_id: str | None = None
) -> list[PublishProblem]:
    """What a publish of the draft `spec` would be refused for, read now, for a save to warn about: every model
    setting no model of it accepts, and the first other refusal of `check_publishable`. Reads only."""
    problems = model_setting_problems(spec)
    try:
        check_publishable(conn, tenant_id, spec, agent_id=agent_id)
    except DefinitionUnavailable:
        pass  # could not be checked now: not a fault of the draft
    except DefinitionError as exc:
        if all(p.message != exc.detail for p in problems):
            problems.append(PublishProblem(exc.detail))
    return problems


# Publish warnings (agent capabilities milestone, AC.7): advice in the publish and restore
# responses, never a refusal. Each is {code, path, message}.
WARNING_COST_CAP_UNPRICED = "cost_cap_unpriced_model"
WARNING_REDACTION_FIXED_VALUES = "redaction_may_break_output_schema"
WARNING_MODEL_CANNOT_CALL_TOOLS = "model_cannot_call_tools"
WARNING_TOOL_CALLING_UNKNOWN = "model_tool_calling_unknown"

# (provider, name) -> what the provider reports about the model's tool calling, None when it says nothing.
ToolCallingReport = Callable[[str, str], bool | None]


# _price_status: what the worker's price lookup (eap_pricing) says about one model.
PRICE_UNUSABLE = "unusable"  # the override file is unreadable, invalid, or named by the environment but missing


def _price_status(model_id: str, today: date) -> str:
    """How the worker would price a request of `model_id` today: PRICE_UNUSABLE when the override
    file (EAP_MODEL_PRICES_FILE) cannot be used, so the worker prices nothing at all; otherwise
    eap_pricing.price_known's "priced", "zero" or "unpriced". The same lookup as the worker's
    price() (eap_pricing.price_request: override file, then genai-prices for direct providers), so
    the publish warning and the recorded cost can never disagree."""
    overrides = load_overrides()
    if isinstance(overrides, InvalidPriceFile):
        return PRICE_UNUSABLE
    return price_known(model_id, today, overrides)


def cost_cap_zero_reason(provider: str, name: str, day: date) -> str | None:
    """Why requests of `provider:name` count as $0 toward a cost cap on `day` (no usable price
    file, a $0 price, or no price at all), None when the worker prices them above $0. The shared
    reason of the agent and workflow publish warnings `cost_cap_unpriced_model`."""
    model_id = f"{provider}:{name}"
    status_ = _price_status(model_id, day)
    if status_ == PRICE_UNUSABLE:
        return (
            "the model price override file is unreadable, invalid or missing, so no model has a price; "
            "its requests count as $0"
        )
    if status_ == PRICE_ZERO:
        return f"'{model_id}' is priced at $0, so its requests count as $0"
    if status_ == PRICE_UNPRICED:
        where = (
            "the model price override file"
            if provider in OVERRIDE_ONLY_PROVIDERS
            else "the model price override file or genai-prices"
        )
        return f"'{model_id}' has no price in {where}; its requests count as $0"
    return None


def cost_cap_warnings(spec: AgentSpec, today: date | None = None) -> list[dict[str, str]]:
    """With `limits.max_cost_usd`, one warning per model of the chain (primary, then fallbacks)
    whose requests will count as $0 toward the cap: recorded without a price, or priced at $0 (the
    repository's default price file prices `test:*` and `litellm:*` at 0).

    The lookup is the worker's (`_price_status`): a model with neither an override entry nor a
    genai-prices price (genai-prices is never consulted for `test` and `litellm`) is unpriced, a
    genai-priced model is not warned about, and an unusable override file prices nothing, so then
    every model of the chain is warned about."""
    if spec.limits is None or spec.limits.max_cost_usd is None:
        return []
    day = today or datetime.now(timezone.utc).date()
    chain = [("model", spec.model)] + [(f"fallback_models[{i}]", ref) for i, ref in enumerate(spec.fallback_models)]
    warnings: list[dict[str, str]] = []
    for path, ref in chain:
        reason = cost_cap_zero_reason(ref.provider, ref.name, day)
        if reason is None:
            continue
        warnings.append({"code": WARNING_COST_CAP_UNPRICED, "path": path, "message": f"{path}: {reason} toward limits.max_cost_usd, so the cost limit may not stop the run"})
    return warnings


def _fixed_string_paths(schema: Any, path: str = "") -> list[str]:
    """JSON paths (into the output object, `items[]` for array items) of every schema node that
    fixes a string value through `enum` or `const`."""
    if not isinstance(schema, dict):
        return []
    found: list[str] = []
    values = list(schema.get("enum") or []) + ([schema["const"]] if "const" in schema else [])
    if any(isinstance(v, str) for v in values):
        found.append(path or "$")
    for name, sub in (schema.get("properties") or {}).items():
        found += _fixed_string_paths(sub, f"{path}.{name}" if path else name)
    if isinstance(schema.get("items"), dict):
        found += _fixed_string_paths(schema["items"], f"{path}[]" if path else "[]")
    return found


def _redaction_warnings(spec: AgentSpec) -> list[dict[str, str]]:
    """With structured output, an output processor that redacts (`pii_redact` or `regex_blocklist`
    with action `redact`) rewrites string fields; a redacted `enum` or `const` string no longer
    validates, and the run then ends `output_blocked` (schema_invalid_after_processing)."""
    if spec.output is None:
        return []
    fields = _fixed_string_paths(spec.output.json_schema)
    if not fields:
        return []
    warnings: list[dict[str, str]] = []
    for i, processor in enumerate(spec.output_processors):
        if processor.type not in ("pii_redact", "regex_blocklist") or processor.config.action != "redact":
            continue
        path = f"output_processors[{i}]"
        warnings.append({"code": WARNING_REDACTION_FIXED_VALUES, "path": path, "message": (
                f"{path}: {processor.type} redacts output text, and the output schema fixes string values "
                f"({', '.join(fields[:5])}); a redacted value fails the schema and the run ends output_blocked"
            )})
    return warnings


def tool_calling_warnings(spec: AgentSpec, reported: ToolCallingReport | None = None) -> list[dict[str, str]]:
    """For a spec that offers its model any tool, one warning per model of the chain (primary, then fallbacks) that
    cannot call tools, or is not known to (eap_schemas.tool_calling). Without `reported`, only the operator's
    declaration and the static table answer."""
    uses = spec_tool_uses(spec)
    if not uses:
        return []
    chain = [("model", spec.model)] + [(f"fallback_models[{i}]", ref) for i, ref in enumerate(spec.fallback_models)]
    warnings: list[dict[str, str]] = []
    for path, ref in chain:
        support = tool_calling_support(
            ref.provider, ref.name, None if reported is None else reported(ref.provider, ref.name))
        if support:
            continue
        model_id = f"{ref.provider}:{ref.name}"
        needs = f"this agent uses tools ({', '.join(uses)})"
        if support is False:
            code = WARNING_MODEL_CANNOT_CALL_TOOLS
            message = (f"{path}: model '{model_id}' does not call tools, but {needs}; its runs would answer without "
                       f"ever calling one. Choose a model that calls tools")
        else:
            code = WARNING_TOOL_CALLING_UNKNOWN
            message = (f"{path}: it is not known whether model '{model_id}' calls tools, and {needs}. If it does, "
                       f"add it to {TOOL_CALLING_MODELS_ENV}")
        warnings.append({"code": code, "path": path, "message": message})
    return warnings


WARNING_CONNECTION_NOT_FOUND = "connection_not_found"
WARNING_CONNECTION_MODE_UNSUPPORTED = "connection_mode_unsupported"


def connection_warning(conn: Connection, tenant_id: str, name: str) -> tuple[str, str] | None:
    """(code, what to say) for a connection a definition names that is missing, or whose auth mode a step cannot
    use. A warning, not a refusal: the connection can be set up after the publish, and the call answers its code."""
    row = ConnectionStore(conn.engine).get_by_name(tenant_id, name)
    if row is None:
        return WARNING_CONNECTION_NOT_FOUND, f"there is no connection '{name}'"
    if row.kind not in STEP_MODES:
        return WARNING_CONNECTION_MODE_UNSUPPORTED, (
            f"connection '{name}' signs in with {row.kind}, which a call cannot use yet")
    return None


def agent_connection_warnings(conn: Connection, tenant_id: str, spec: AgentSpec) -> list[dict[str, str]]:
    """`connection_warning` for each of the agent's connections."""
    warnings = []
    for i, name in enumerate(spec.connections):
        if found := connection_warning(conn, tenant_id, name):
            code, message = found
            warnings.append({"code": code, "path": f"connections[{i}]", "message": f"connections[{i}]: {message}"})
    return warnings


def publish_warnings(spec: AgentSpec, reported: ToolCallingReport | None = None) -> list[dict[str, str]]:
    """Publish-time advice for a spec that passed _check_publishable (publish and restore)."""
    return cost_cap_warnings(spec) + _redaction_warnings(spec) + tool_calling_warnings(spec, reported)



def agent_secret_warnings(
    conn: Connection, tenant_id: str, spec: dict[str, Any] | None, granted: set[str] | None,
) -> list[dict[str, str]]:
    """`eap_schemas.permissions.secret_warnings` with the tenant's facts read: which names exist, which are reserved for
    an OAuth client, and what a publish grants because the agent's workflow tools use it. `granted`: see there."""
    if not isinstance(spec, dict):
        return []
    named = set(grant_uses(spec, "agent").secrets)
    if isinstance(spec.get("instructions"), str):
        named |= {n for raw in secret_names(spec["instructions"], embedded=True) for n in (raw, raw.rstrip(".-"))}
    if not named:
        return []
    covered: tuple[str, ...] = tuple(
        n for child in tool_workflow_specs(conn, tenant_id, spec) for n in grant_uses(child, "workflow").secrets)
    store = SecretStore(conn.engine, None)
    existing = {row["name"] for row in store.names(tenant_id)}
    return secret_warnings(
        spec, existing=existing, reserved=store.reserved(tenant_id, named & existing), granted=granted, covered=covered)


def _check_memory_features(spec: AgentSpec) -> None:
    """Memory's embedding models (semantic recall, RM.14) must pass the embedding allowlist
    (EAP_ALLOWED_EMBEDDING_MODELS) with known dimensions: 422 naming the first that does not, 503
    when the allowlist itself is misconfigured. The worker re-checks before every embedding call
    and records a failed `embedding` event instead of failing the turn."""
    memory = spec.memory
    if memory is None:
        return
    models = memory.embedding_models()
    if not models:
        return
    try:
        policy = EmbeddingModelPolicy.from_env()
    except ValueError as exc:  # checked at startup; the environment changed under the process
        # Fixed text and the exception type only (no environment value), as eap_observability.log_failure logs.
        log.error("embedding model allowlist invalid code=embedding_policy_invalid error_type=%s", type(exc).__name__)
        raise refuse(
            status_code=503,
            detail="the embedding model allowlist (EAP_ALLOWED_EMBEDDING_MODELS) is misconfigured",
        ) from None
    for model_id in models:
        try:
            policy.resolve(model_id)
        except EmbeddingModelNotAllowed as exc:
            raise refuse(status_code=422, detail=f"memory.semantic_recall: {exc}") from None


def _check_shared_memory(conn: Connection, tenant_id: str, spec: AgentSpec) -> None:
    """Every attached shared memory store must be a live store of the principal's tenant whose embedding model is
    still allowlisted: 422 naming the first that is not (another tenant's is reported like an unknown one). Whether
    the agent may read or write it is the authorisation service's question (agent grants), not this check's."""
    refs = (spec.memory.shared if spec.memory is not None else None) or ()
    if not refs:
        return
    found = {
        s["id"]: s
        for s in SharedMemoryStore(conn.engine).list(tenant_id, include_archived=True, ids=[r.store_id for r in refs])
    }
    policy = EmbeddingModelPolicy.from_env()
    for ref in refs:
        store = found.get(ref.store_id)
        if store is None:
            raise refuse(status_code=422, detail=f"memory store '{ref.store_id}' does not exist in this tenant")
        if store["archived"]:
            raise refuse(status_code=422, detail=f"memory store '{store['name']}' is archived")
        try:
            policy.resolve(store["embedding_model"])
        except EmbeddingModelNotAllowed as exc:
            raise refuse(status_code=422, detail=f"memory store '{store['name']}': {exc}") from None


def _check_platform_tools(spec: AgentSpec) -> None:
    """No built-in or MCP tool may take a reserved platform tool name (`retrieve`,
    `update_working_memory`), checked for every spec (AgentSpec itself checks only specs that use
    knowledge or memory, so stored specs keep validating). Hidden platform tools (knowledge.search)
    are for tool runs only and never part of an agent."""
    conflicts = reserved_tool_name_conflicts(spec)
    if conflicts:
        raise refuse(
            status_code=422, detail=f"tool name '{conflicts[0]}' is reserved for a platform tool"
        )
    for tool_id in spec.tools:
        if tool_id in HIDDEN_TOOL_DECLARATIONS:
            raise refuse(
                status_code=422, detail=f"tool '{tool_id}' is a platform tool and cannot be added to an agent"
            )
        if tool_id in WORKFLOW_STEP_ONLY_TOOL_IDS:
            raise refuse(status_code=422, detail=workflow_step_only_message(tool_id), code="tool_not_allowed")
        if tool_id in unavailable_tool_ids():
            raise refuse(status_code=422, detail=unavailable_tool_message(tool_id), code="tool_not_allowed")


def _check_knowledge_bases(conn: Connection, tenant_id: str, spec: AgentSpec) -> None:
    """Every attached knowledge base must exist in the principal's tenant (422 naming the first that
    does not). Another tenant's knowledge base is reported exactly like an unknown one. A knowledge
    base deleted after publish (or from a draft, whose test runs skip this check) gives the run's
    retrieve tool a model-visible error instead."""
    ids = [ref.id for ref in spec.knowledge_bases]
    if not ids:
        return
    existing = KnowledgeStore(conn.engine).existing_knowledge_base_ids(tenant_id, ids)
    for kb_id in ids:
        if kb_id not in existing:
            raise refuse(status_code=422, detail=f"knowledge base '{kb_id}' does not exist in this tenant")


def draft_hash(draft_spec: dict | None) -> str | None:
    """Canonical hash of a stored draft, or None when it no longer validates."""
    if draft_spec is None:
        return None
    try:
        return canonical_spec_hash(AgentSpec.model_validate(draft_spec))
    except ValidationError:
        return None


def validate_stored_draft(draft_spec: dict) -> AgentSpec:
    """The agent's stored draft as an AgentSpec, or 422 when it no longer validates (e.g. a row
    written under older rules). Shared by publish and draft runs (run_options._draft_target) so the
    two answers cannot drift. The detail names the first error's location and Pydantic message; such
    a message may quote a value from the draft itself, which only the draft's own tenant sees."""
    try:
        return AgentSpec.model_validate(draft_spec)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {"loc": (), "msg": "invalid"}
        where = ".".join(str(p) for p in first.get("loc", ())) or "spec"
        raise refuse(
            status_code=422,
            detail=f"The draft is not a valid agent spec ({where}: {first.get('msg', 'invalid')}); fix it in the editor",
        ) from None
