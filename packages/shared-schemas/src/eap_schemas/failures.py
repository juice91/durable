"""Whose problem a failed run or step is (docs/agents/supervision.md, "Why a run failed").

The platform computes it from what a failure stores: the stable error code and the fixed `"<Type>: <message>"` text of
`runs.error` and the run's events, plus a few structured fields. No model takes part, and nothing is stored: the same
record always classifies the same. A code nobody listed here is `unknown`, never a guess. Pure: no I/O."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Literal, get_args

FailureClass = Literal[
    "model_provider", "external_service", "platform", "workflow_definition", "approval_or_input", "unknown"
]
FAILURE_CLASSES: tuple[FailureClass, ...] = get_args(FailureClass)
# Changing a workflow cannot fix these: they are reported, never handed to the Architect.
INFRASTRUCTURE_CLASSES: frozenset[str] = frozenset({"model_provider", "external_service", "platform"})

_CODES: dict[FailureClass, tuple[str, ...]] = {
    "model_provider": (
        "model_api_error", "model_timeout", "model_http_error", "fallback_exhausted",
        "embedding_failed", "embedding_timeout", "embedding_rate_limited",
    ),
    "external_service": ("http_timeout", "http_connect_failed"),
    "platform": (
        "run_stranded", "internal_error", "run_not_started", "superseded", "derived_run_mismatch",
        "side_effect_outcome_unknown", "secret_unreadable", "memory_redaction_failed", "knowledge_base_deleted",
        "management_unavailable", "control_unavailable",
    ),
    "approval_or_input": (
        "approval_rejected", "approval_timeout", "pause_timed_out", "cancelled_by_user", "run_cancelled",
        "child_run_cancelled", "input_invalid", "permission_denied", "input_blocked", "attachment_gone",
        "attachment_too_large",
    ),
    "workflow_definition": (
        # the definition does not hold together, or points at something that cannot run
        "workflow_spec_invalid", "workflow_version_not_found", "workflow_not_found", "workflow_not_published",
        "workflow_archived", "workflow_depth_exceeded", "agent_not_found", "agent_archived", "unknown_tool",
        "tool_not_allowed", "model_not_allowed", "output_mode_unsupported", "request_context_invalid",
        "attachment_unsupported",
        # what its steps compute does not fit
        "input_ref_missing", "output_invalid", "child_input_invalid", "tool_input_invalid", "step_output_too_large",
        "step_output_not_json", "workflow_context_too_large", "step_limit_exceeded", "sleep_invalid", "sleep_too_long",
        "timeout_invalid", "timeout_too_long", "loop_items_exceeded", "loop_items_not_list", "loop_max_iterations",
        "loop_state_too_large", "loop_body_step_not_allowed", "loop_in_parallel_not_allowed",
        "loop_ref_not_on_every_path", "workflow_too_many_executions", "workflow_concurrency_exceeded",
        "tool_call_repeated", "client_tool_args_invalid", "usage_limit_exceeded", "run_budget_exceeded",
        # a built-in tool refused the arguments the step gave it
        "url_not_https", "host_not_allowed", "body_conflict", "reducer_conflict", "max_response_bytes_too_large",
        "response_too_large",
        "redirect_refused", "outbound_blocked", "body_source_rejected", "expression_invalid", "selector_invalid",
        "invalid_pattern", "invalid_tag", "no_patterns", "now_invalid", "base_url_invalid", "feed_args_invalid",
        "html_too_large", "html_too_complex", "result_too_large",
    ),
}
_BY_CODE: dict[str, FailureClass] = {code: cls for cls, codes in _CODES.items() for code in codes}

# Why an MCP server's tool was unavailable (`McpToolUnavailable`: "... is unavailable (<code>)").
_MCP: dict[str, FailureClass] = {
    **dict.fromkeys(
        ("unauthorized", "http_status", "timeout", "tls_failed", "connect_failed", "transport_error",
         "protocol_error", "connection_failed", "redirect_refused", "response_too_large", "unsupported_encoding"),
        "external_service"),
    **dict.fromkeys(("server_not_found", "tool_not_found"), "workflow_definition"),
}
# Client errors that are about the request itself (a prompt too long, a field the model refuses), not an outage.
_REQUEST_REFUSED = frozenset({400, 413, 422})
# Failures of a step that could not use what it was given: when that came from a request the target refused, the
# target is the cause.
_AFTER_REFUSAL = frozenset({
    "input_ref_missing", "tool_input_invalid", "output_invalid", "child_input_invalid", "step_output_too_large",
    "loop_items_not_list", "feed_invalid", "html_unparseable",
})

_HTTP = re.compile(r"\bHTTP (\d{3})\b")
_MCP_CODE = re.compile(r"is unavailable \(([a-z0-9_]{1,64})\)")
_CHILD_CODE = re.compile(r"\bfailed: ([a-z][a-z0-9_]{0,63})")
_MAX_SHORT = 300
# A tool step's `{error}` answer carries the tool's own words; only these tools' messages are fixed text.
_FIXED_TOOL_MESSAGES = frozenset({"http_timeout", "http_connect_failed", "url_not_https", "host_not_allowed",
                                  "body_conflict",
                                  "reducer_conflict", "max_response_bytes_too_large"})
_SUB_WORKFLOW = re.compile(r"^(SubWorkflowError: sub-workflow run \S+ (?:failed|was cancelled): [a-z][a-z0-9_]{0,63})")
_REFUSED_CALL = re.compile(r"^(ToolCallRepeated: .*? after it was refused)")


def classify_failure(
    error_code: str | None, error: str | None = None, *, data: Mapping[str, Any] | None = None,
    upstream_refused: bool = False,
) -> FailureClass:
    """The class of a failure. `error`: its stored `"<Type>: <message>"`; `data`: the `run_failed` / `step_failed`
    event's data (`cause`, `failed_attempts`, `child_error_code`); `upstream_refused`: the step reads the output of a
    request its target answered with an error status."""
    code = error_code or ""
    text = error or ""
    data = data or {}
    if upstream_refused and code in _AFTER_REFUSAL:
        return "external_service"
    if code in ("child_run_failed", "child_run_cancelled"):
        child = str(data.get("child_error_code") or "")
        if child in ("child_run_failed", "child_run_cancelled"):
            found = _CHILD_CODE.findall(text)
            child = found[-1] if found else ""
        if code == "child_run_cancelled":
            return "approval_or_input"
        return "unknown" if child.startswith("child_run_") or not child else classify_failure(child, text)
    if code == "fallback_exhausted":
        cause = str(data.get("cause") or "model_api_error")
        attempts = data.get("failed_attempts")
        first = attempts[0] if isinstance(attempts, list) and attempts and isinstance(attempts[0], Mapping) else {}
        status = first.get("http_status")
        if cause == "model_http_error" and status in _REQUEST_REFUSED:
            return "unknown"
        return "model_provider" if cause == "fallback_exhausted" else classify_failure(cause, None)
    if code == "model_http_error":
        status_in_text = _HTTP.search(text)
        if status_in_text and int(status_in_text.group(1)) in _REQUEST_REFUSED:
            return "unknown"
    if code == "mcp_tool_unavailable":
        reason = _MCP_CODE.search(text)
        return "unknown" if reason is None else _MCP.get(reason.group(1), "platform")
    return _BY_CODE.get(code, "unknown")


def short_error(error: str | None, error_code: str | None) -> str | None:
    """A failure's message as a Bot may read it: the platform's own fixed words, at most 300 characters. A tool's own
    message, a child's message and a refused call's detail can quote anything they received, so they are left out.
    Callers still redact credential-shaped text."""
    if not error:
        return None
    if error.startswith("ToolError:") and error_code not in _FIXED_TOOL_MESSAGES:
        return f"ToolError: the tool reported an error ({error_code or 'tool_error'})"
    for pattern in (_SUB_WORKFLOW, _REFUSED_CALL):
        found = pattern.match(error)
        if found:
            return found.group(1)
    return error if len(error) <= _MAX_SHORT else error[:_MAX_SHORT] + "…"


__all__ = ["FAILURE_CLASSES", "FailureClass", "INFRASTRUCTURE_CLASSES", "classify_failure", "short_error"]
