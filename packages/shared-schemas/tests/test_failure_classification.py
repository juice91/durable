"""The platform's failure classification (eap_schemas.failures, docs/agents/supervision.md): computed from the stored
error code and the fixed error text, never by a model."""

from __future__ import annotations

import pytest

from eap_schemas.failures import FAILURE_CLASSES, classify_failure, short_error


def of(code, error=None, **kw):
    return classify_failure(code, error, **kw)


def http(status: int) -> str:
    return f"ModelHTTPError: the model provider returned HTTP {status}"


@pytest.mark.parametrize("code, error", [
    ("model_http_error", http(500)),
    ("model_http_error", http(503)),
    ("model_http_error", http(401)),
    ("model_http_error", http(403)),
    ("model_http_error", http(429)),
    ("model_http_error", http(404)),
    ("model_http_error", "ModelServerError: the model provider returned HTTP 500"),
    ("model_http_error", "ModelHTTPError: the model provider request failed"),
    ("model_api_error", "ModelAPIError: the model provider request failed"),
    ("model_timeout", "ReadTimeout: the model did not respond in time"),
    ("fallback_exhausted", "FallbackExceptionGroup: every model of the agent's fallback chain failed"),
    ("embedding_timeout", None),
    ("embedding_rate_limited", None),
    ("embedding_failed", None),
])
def test_a_model_that_is_down_refusing_or_silent_is_the_model_provider(code, error):
    assert of(code, error) == "model_provider"


@pytest.mark.parametrize("status", [400, 413, 422])
def test_a_request_the_model_refuses_as_invalid_is_not_called_an_outage(status):
    assert of("model_http_error", http(status)) == "unknown"


def test_a_fallback_chain_is_classified_by_its_cause():
    data = {"cause": "model_http_error", "failed_attempts": [{"model_id": "a:b", "http_status": 400}]}
    assert of("fallback_exhausted", None, data=data) == "unknown"
    data = {"cause": "model_timeout"}
    assert of("fallback_exhausted", None, data=data) == "model_provider"


@pytest.mark.parametrize("code, error", [
    ("http_timeout", "ToolError: the request timed out"),
    ("http_connect_failed", "ToolError: the connection could not be made"),
    ("mcp_tool_unavailable", "McpToolUnavailable: MCP tool 'a/b' is unavailable (unauthorized)"),
    ("mcp_tool_unavailable", "McpToolUnavailable: MCP tool 'a/b' is unavailable (http_status)"),
    ("mcp_tool_unavailable", "McpToolUnavailable: MCP tool 'a/b' is unavailable (connect_failed)"),
    ("mcp_tool_unavailable", "McpToolUnavailable: MCP tool 'a/b' is unavailable (timeout)"),
])
def test_a_target_that_cannot_be_reached_or_refuses_is_an_external_service(code, error):
    assert of(code, error) == "external_service"


@pytest.mark.parametrize("code", ["input_ref_missing", "tool_input_invalid", "output_invalid", "step_output_too_large",
                                  "feed_invalid", "internal_error_after_upstream"])
def test_a_failure_that_follows_a_refused_request_is_the_external_service(code):
    expected = "unknown" if code == "internal_error_after_upstream" else "external_service"
    assert of(code, None, upstream_refused=True) == expected


@pytest.mark.parametrize("code", [
    "run_stranded", "internal_error", "run_not_started", "derived_run_mismatch", "side_effect_outcome_unknown",
    "secret_unreadable", "superseded", "memory_redaction_failed",
])
def test_the_platforms_own_errors(code):
    assert of(code) == "platform"


@pytest.mark.parametrize("code", ["server_disabled", "runtime_failed", "runtime_start_timeout", "secret_not_found",
                                  "address_blocked"])
def test_an_mcp_server_the_platform_cannot_use(code):
    error = f"McpToolUnavailable: MCP tool 'a/b' is unavailable ({code})"
    assert of("mcp_tool_unavailable", error) == "platform"


@pytest.mark.parametrize("code", [
    "input_ref_missing", "output_invalid", "tool_input_invalid", "workflow_spec_invalid", "child_input_invalid",
    "unknown_tool", "tool_not_allowed", "model_not_allowed", "tool_call_repeated", "step_output_too_large",
    "step_output_not_json", "workflow_context_too_large", "step_limit_exceeded", "loop_max_iterations",
    "loop_items_not_list", "sleep_invalid", "timeout_too_long", "workflow_not_found", "agent_not_found",
    "agent_archived", "workflow_archived", "workflow_not_published", "url_not_https", "body_conflict",
    "expression_invalid", "selector_invalid", "invalid_pattern", "response_too_large", "redirect_refused",
    "usage_limit_exceeded", "run_budget_exceeded", "output_mode_unsupported", "request_context_invalid",
])
def test_the_workflows_own_problem(code):
    assert of(code) == "workflow_definition"


@pytest.mark.parametrize("code", ["server_not_found", "tool_not_found"])
def test_an_mcp_tool_that_does_not_exist_is_the_workflows_problem(code):
    error = f"McpToolUnavailable: MCP tool 'a/b' is unavailable ({code})"
    assert of("mcp_tool_unavailable", error) == "workflow_definition"


@pytest.mark.parametrize("code", ["approval_rejected", "approval_timeout", "pause_timed_out", "cancelled_by_user",
                                  "run_cancelled", "input_invalid", "permission_denied", "input_blocked",
                                  "attachment_gone"])
def test_a_person_or_the_input_stopped_it(code):
    assert of(code) == "approval_or_input"


@pytest.mark.parametrize("code", ["something_new", "evaluate_failed", "unexpected_model_behavior", None])
def test_what_the_platform_cannot_tell_stays_unknown(code):
    assert of(code) == "unknown"


def test_a_sub_workflow_is_classified_by_the_childs_failure():
    data = {"child_run_id": "c", "child_error_code": "model_http_error"}
    error = f"SubWorkflowError: sub-workflow run c failed: model_http_error ({http(502)})"
    assert of("child_run_failed", error, data=data) == "model_provider"
    nested = ("SubWorkflowError: sub-workflow run c failed: child_run_failed (SubWorkflowError: sub-workflow run d "
              "failed: input_ref_missing (WorkflowStepError: a $ref in the step input does not resolve))")
    assert of("child_run_failed", nested, data={"child_error_code": "child_run_failed"}) == "workflow_definition"
    assert of("child_run_cancelled", None, data={"child_error_code": "run_cancelled"}) == "approval_or_input"


def test_every_answer_is_a_known_class():
    assert set(FAILURE_CLASSES) == {
        "model_provider", "external_service", "platform", "workflow_definition", "approval_or_input", "unknown"}


# ------------------------------------------------------------------------------------------- the short message


def test_the_message_of_a_platform_error_is_kept_and_bounded():
    assert short_error(http(500), "model_http_error") == http(500)
    assert len(short_error("X: " + "y" * 900, "input_ref_missing")) <= 301


def test_a_tools_own_words_never_come_through():
    shown = short_error("ToolError: the site said: password=hunter2 <html>body</html>", "upstream_refused")
    assert shown == "ToolError: the tool reported an error (upstream_refused)"
    assert short_error("ToolError: the request timed out", "http_timeout") == "ToolError: the request timed out"


def test_a_childs_words_and_a_refused_calls_detail_never_come_through():
    sub = "SubWorkflowError: sub-workflow run c failed: boom (ToolError: token abc123)"
    assert short_error(sub, "child_run_failed") == "SubWorkflowError: sub-workflow run c failed: boom"
    repeated = ("ToolCallRepeated: the model repeated the same call to tool 'x' after it was refused: value 'abc123' "
                "is invalid")
    assert short_error(repeated, "tool_call_repeated") == (
        "ToolCallRepeated: the model repeated the same call to tool 'x' after it was refused")


def test_no_error_is_no_message():
    assert short_error(None, None) is None
