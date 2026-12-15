"""Run failures as stable codes and user-safe messages, never exception text.

A failed run stores `runs.error` and a `run_failed` event that the run's tenant sees in Studio and
over the API. Exception text is not safe to store or show: a provider error can carry the rejected
request, model output or a raw response body, and a tool error can quote anything it received. So
the stored error is `"<ExceptionType>: <fixed message for that class>"`, built only from the class
and structured fields that come from the published spec or the platform (a model id, a tool id, an
HTTP status code). Logs and spans get only the code and the exception type (eap_observability).

The exception chain is searched (`__cause__`, `__context__`, exception groups, and the attempts
inside DBOS's DBOSMaxStepRetriesExceeded) so a wrapped failure is classified by its real cause.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from typing import Any

from pydantic_ai.exceptions import (
    FallbackExceptionGroup,
    ModelAPIError,
    ModelHTTPError,
    ModelRequestTimeout,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
    UserError,
)

from eap_observability import exception_type
from eap_run_store import RunCancelled
from eap_runtime import SideEffectOutcomeUnknown, ToolNotAllowedError, UnknownToolError
from eap_schemas.evals import EvalSuiteInvalid
from eap_schemas.limits import USAGE_LIMIT_KWARGS, RunBudgetExceeded
from eap_schemas.models_policy import ModelNotAllowed
from eap_schemas.output import OutputInvalid
from eap_schemas.run_ids import DERIVED_RUN_MISMATCH
from eap_schemas.workflow_scope import LOOP_ERROR_MESSAGES, LOOP_WORKFLOW_FAILURES
from eap_worker.attachments import AttachmentGone, AttachmentTooLarge, AttachmentUnsupported
from eap_worker.client_tools import ClientToolArgsInvalid
from eap_worker.mcp import McpToolUnavailable

_MAX_FIELD = 200


class ToolInputInvalid(Exception):
    """A tool test run's input does not match the tool's input model (re-checked in the worker)."""

    def __init__(self, tool_id: str) -> None:
        self.tool_id = tool_id
        # args are the constructor arguments, so pickle (DBOS step errors) rebuilds it exactly.
        super().__init__(tool_id)

    def __str__(self) -> str:
        return f"input does not match tool {self.tool_id!r}"


MODEL_TIMEOUT = "model_timeout"
MODEL_TIMEOUT_MESSAGE = "the model did not respond in time"
REQUEST_CONTEXT_INVALID_MESSAGE = "the request context does not match the agent's context fields"


class RequestContextInvalid(Exception):
    """The run's request context does not satisfy the spec's `context_fields` (e.g. a required field
    is missing, as in a workflow agent step, which runs with an empty context). Carries no values."""

    def __init__(self) -> None:
        super().__init__()  # pickle-safe: no constructor arguments

    def __str__(self) -> str:
        return REQUEST_CONTEXT_INVALID_MESSAGE


class ToolCallRepeated(Exception):
    """The model repeated a tool call with identical arguments after a validation error (see
    `capabilities.SpecCapability.on_tool_validate_error`). Carries the tool id and the first validation
    message, so the person reads what the tool refused. Pickle-safe."""

    def __init__(self, tool: str, detail: str) -> None:
        self.tool = tool
        self.detail = detail
        super().__init__(tool, detail)

    def __str__(self) -> str:
        return (
            f"the model repeated the same call to tool '{self.tool}' after it was refused: {self.detail}"
        )


class InputBlocked(Exception):
    """An input processor (P0.17) blocked the turn's input: the main model is never called. Carries
    no text, only the processor's position and type (from the published spec)."""

    def __init__(self, index: int, processor_type: str) -> None:
        self.index = index
        self.processor_type = processor_type
        super().__init__(index, processor_type)  # pickle-safe

    def __str__(self) -> str:
        return f"input blocked by input_processors[{self.index}] ({self.processor_type})"


class OutputBlocked(Exception):
    """An output processor (P0.17) blocked a model response: it is never stored or shown.

    `reason` (AC.4) is a fixed code when the block is not a processor's own verdict:
    SCHEMA_INVALID_AFTER_PROCESSING when the processed structured output no longer matches the
    output schema (e.g. a redaction broke a `const` or `minLength`)."""

    def __init__(self, index: int, processor_type: str, reason: str | None = None, phase: str = "output") -> None:
        self.index = index
        self.processor_type = processor_type
        self.reason = reason
        # `stream` or `output`: with a structured output both lists are checked, so the index alone is ambiguous.
        self.phase = phase
        super().__init__(index, processor_type, reason, phase)  # pickle-safe

    def __str__(self) -> str:
        suffix = f": {self.reason}" if self.reason else ""
        return f"output blocked by {self.phase}_processors[{self.index}] ({self.processor_type}){suffix}"


SCHEMA_INVALID_AFTER_PROCESSING = "schema_invalid_after_processing"


class OutputModeUnsupported(Exception):
    """The run's model cannot produce the spec's structured output mode (AC.4: `native` on a model
    whose profile has no JSON-schema output). Raised at the first model request; no output."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        super().__init__(mode)  # pickle-safe

    def __str__(self) -> str:
        return f"the model does not support {self.mode} structured output"


# Pydantic AI's fixed UserError text when NativeOutput meets a model without JSON-schema output.
_NATIVE_UNSUPPORTED = "Native structured output is not supported by this model"


CLIENT_TOOL_ARGS_INVALID_MESSAGE = "the model's arguments for a client tool kept failing the tool's schema"

# The fixed, user-safe messages of a blocked turn (stored as runs.error and in run_failed).
INPUT_BLOCKED_MESSAGE = "the message was blocked by this agent's input processors"
OUTPUT_BLOCKED_MESSAGE = "the answer was blocked by this agent's output processors"
SCHEMA_INVALID_AFTER_PROCESSING_MESSAGE = (
    "the answer no longer matched the output schema after this agent's output processors"
)
OUTPUT_INVALID_MESSAGE = "the answer did not match the agent's output schema within the allowed retries"
OUTPUT_MODE_UNSUPPORTED_MESSAGE = (
    "the model does not support this structured output mode; use tool mode or another model"
)


USAGE_LIMIT_MESSAGE = "the run exceeded a usage limit"
RUN_BUDGET_EXCEEDED_MESSAGE = "the run reached its cost limit"
FALLBACK_EXHAUSTED_MESSAGE = "every model of the agent's fallback chain failed"

# pydantic_ai.usage.UsageLimits keyword -> our UsageLimitsSpec field (AC.5: run_failed `limit`).
_LIMIT_FIELDS = {kwarg: field for field, kwarg in USAGE_LIMIT_KWARGS.items()}
# Pydantic AI's fixed texts: "... exceed the request_limit of 2", "Exceeded the output_tokens_limit of 9 (...)".
_LIMIT_RE = re.compile(r"\b([a-z_]+_limit) of (\d+)\b")


DEFAULT_REQUEST_LIMIT = 50  # pydantic_ai.usage.UsageLimits().request_limit (no `limits.max_requests`)

# Token cap field -> the RunUsage counter it caps (Pydantic AI's check_tokens: count > cap breaks it).
_TOKEN_COUNTERS = {
    "max_input_tokens": "input_tokens",
    "max_output_tokens": "output_tokens",
    "max_total_tokens": "total_tokens",
}


def _limit_exceeded(limit: str, value: int) -> UsageLimitExceeded:
    """A UsageLimitExceeded naming `limit` (a UsageLimitsSpec field) structurally: `.limit` and
    `.value` (classify reads them; the message keeps Pydantic AI's keyword form for the fallback)."""
    kwarg = USAGE_LIMIT_KWARGS.get(limit, limit)
    exc = UsageLimitExceeded(f"Exceeded the {kwarg} of {value}")
    exc.limit = limit  # type: ignore[attr-defined]
    exc.value = value  # type: ignore[attr-defined]
    return exc


def token_limit_breach(caps: dict[str, int], usage: Any) -> UsageLimitExceeded | None:
    """AC.5: the usage_limit_exceeded error for the first token cap the run's usage (`RunUsage`,
    recorded responses only, so deterministic on replay) is OVER (a count equal to its cap passes),
    or None. Pure: the caller records the response's usage row before raising it."""
    for field, cap in caps.items():
        count = int(getattr(usage, _TOKEN_COUNTERS[field], 0) or 0)
        if count > cap:
            return _limit_exceeded(field, cap)
    return None


def check_token_limits(caps: dict[str, int], usage: Any) -> None:
    """Raise token_limit_breach's error, if any."""
    breach = token_limit_breach(caps, usage)
    if breach is not None:
        raise breach


def describe_usage_limit(exc: BaseException, limits: Any, usage: Any) -> None:
    """AC.5: give a Pydantic AI UsageLimitExceeded (request or tool-call cap) its `.limit` and
    `.value` from the spec and the run's counters, not from the message text. Leaves it as is when
    already described, or when no limit can be told apart (classify then falls back to the text)."""
    if getattr(exc, "limit", None) is not None:
        return
    max_requests = getattr(limits, "max_requests", None) or DEFAULT_REQUEST_LIMIT
    max_tool_calls = getattr(limits, "max_tool_calls", None)
    caps = {"max_requests": max_requests, "max_tool_calls": max_tool_calls}
    # 1. The limit Pydantic AI says tripped: its error names the UsageLimits keyword it checked (a
    #    fixed identifier, e.g. `tool_calls_limit`); the value comes from the spec, not the text. A
    #    tool-call breach on the last allowed request has requests AT their cap, so the counters
    #    alone cannot tell the two apart (review 2026-11-15).
    match = _LIMIT_RE.search(str(exc))
    named = _LIMIT_FIELDS.get(match.group(1)) if match else None
    if named in caps and caps[named] is not None:
        limit, value = named, caps[named]
    # 2. Unfamiliar wording: the counters. Requests are checked before a request (at the cap = over);
    #    a tool-call breach is projected from the calls about to run, so it is the other case.
    elif int(getattr(usage, "requests", 0) or 0) >= max_requests and max_tool_calls is None:
        limit, value = "max_requests", max_requests
    elif max_tool_calls is not None and int(getattr(usage, "tool_calls", 0) or 0) >= max_tool_calls:
        limit, value = "max_tool_calls", max_tool_calls
    elif int(getattr(usage, "requests", 0) or 0) >= max_requests:
        limit, value = "max_requests", max_requests
    elif max_tool_calls is not None:
        limit, value = "max_tool_calls", max_tool_calls  # the only other cap Pydantic AI enforces for us
    else:
        return
    exc.limit = limit  # type: ignore[attr-defined]
    exc.value = value  # type: ignore[attr-defined]


def usage_limit_data(exc: BaseException) -> dict[str, Any] | None:
    """`{limit: <UsageLimitsSpec field>, value: <the cap>}` for a UsageLimitExceeded: its `.limit`
    and `.value` (set by check_token_limits / describe_usage_limit), else parsed from Pydantic AI's
    fixed message (only the limit's keyword and number are kept, never other text); None when
    neither names a limit we know."""
    limit, value = getattr(exc, "limit", None), getattr(exc, "value", None)
    if isinstance(limit, str) and limit in USAGE_LIMIT_KWARGS and isinstance(value, int):
        return {"limit": limit, "value": value}
    match = _LIMIT_RE.search(str(exc))
    if match is None or match.group(1) not in _LIMIT_FIELDS:
        return None
    return {"limit": _LIMIT_FIELDS[match.group(1)], "value": int(match.group(2))}


def budget_data(exc: BaseException) -> dict[str, Any] | None:
    data = getattr(exc, "data", None)
    if callable(data):
        try:
            value = data()
        except Exception:  # noqa: BLE001 - a re-created class without its fields
            return {"limit": "max_cost_usd"}
        return value if isinstance(value, dict) else None
    return {"limit": "max_cost_usd"}


# Workflow runs (eap_worker.workflow_run): a step or run failure with a stable code and a fixed
# message. The step id comes from the published spec (validated pattern), never from user input.
WORKFLOW_FAILURES: dict[str, tuple[str, str]] = {
    # code: (status, message)
    "approval_rejected": ("failed", "the approval was rejected"),
    "approval_timeout": ("failed", "the approval was not decided before its timeout"),
    "child_run_timeout": ("failed", "the sub-workflow did not finish before the step's deadline and was cancelled"),
    "timeout_invalid": ("failed", "a waiting step's timeout or deadline is not a valid duration or time"),
    "timeout_too_long": ("failed", "a waiting step's timeout or deadline is more than 90 days ahead"),
    "cancelled_by_user": ("failed", "the run was stopped at a step-by-step pause"),
    "pause_timed_out": ("failed", "the step-by-step pause was not continued before its timeout"),
    "agent_not_found": ("failed", "the agent was not found or has no published version"),
    "agent_archived": ("failed", "the step's agent is archived; unarchive it to run this workflow"),
    "input_invalid": ("failed", "the workflow input is not valid JSON (e.g. NaN or Infinity)"),
    "input_ref_missing": ("failed", "a $ref in the step input does not resolve"),
    "step_output_too_large": ("failed", "the step output exceeds the workflow output size limit"),
    "step_output_not_json": ("failed", "the step output is not valid JSON (e.g. NaN or Infinity)"),
    "workflow_context_too_large": ("failed", "the workflow's step outputs exceed the total size limit"),
    "output_invalid": ("failed", "the workflow output does not match the output schema"),
    "workflow_spec_invalid": ("failed", "the published workflow spec is invalid"),
    "workflow_version_not_found": ("failed", "the workflow version was not found"),
    "step_limit_exceeded": ("failed", "the workflow exceeded its step execution limit"),
    "workflow_deadline_exceeded": ("failed", "the workflow exceeded its maximum run time"),
    "sleep_invalid": (
        "failed", "the sleep step's value is not a duration or an ISO 8601 timestamp with an offset",
    ),
    "sleep_too_long": ("failed", "the sleep step would wait longer than 30 days"),
    # `workflow` steps (docs/workflows/sub-workflows.md).
    "workflow_not_found": ("failed", "the step's workflow was not found"),
    "workflow_not_published": ("failed", "the step's workflow had no published version when the run started"),
    "workflow_archived": ("failed", "the step's workflow is archived; unarchive it to run this workflow"),
    "workflow_depth_exceeded": ("failed", "sub-workflows are nested deeper than the platform allows"),
    "child_input_invalid": ("failed", "the step input does not match the sub-workflow's input schema"),
    "child_run_failed": ("failed", "the sub-workflow run failed"),
    "child_run_cancelled": ("failed", "the sub-workflow run was cancelled"),
    # A run found under a step's derived child id that is not the child the step would have created.
    DERIVED_RUN_MISMATCH: ("failed", "the step's run id is already used by a different run"),
    # Workflow loops (LP.2's registered codes and messages, eap_schemas.workflow_scope).
    **LOOP_WORKFLOW_FAILURES,
}


class LoopTickFailed(Exception):
    """The loop tick step itself raised (e.g. a lost database connection; loops D10-D12): raised
    from the original error in workflow code, so the step fails with that error's classification
    (`internal_error` for a DB error) marked `run_level` (RunFailure). A foreach then fails with it
    instead of collecting it as an item's error entry, whether the tick belonged to the foreach or
    to a loop nested in one of its items. Pickle-safe (no arguments)."""

    def __init__(self) -> None:
        super().__init__()

    def __str__(self) -> str:
        return "the loop tick failed"


class WorkflowStepError(Exception):
    """A workflow step (or the run) failed with a known code from WORKFLOW_FAILURES, or with a
    child run's already user-safe (status, code, error) when `error` is given."""

    def __init__(self, code: str, step_id: str | None = None, status: str | None = None, error: str | None = None):
        self.code = code
        self.step_id = step_id
        self.status = status
        self.error = error
        # args are the constructor arguments, so pickle rebuilds it exactly.
        super().__init__(code, step_id, status, error)

    def __str__(self) -> str:
        return f"workflow step {self.step_id!r} failed: {self.code}"


# Eval runs (AC.11, eap_worker.eval_run): an eval run's own failure (never a case's: a failing case
# is a result with status `error`). Fixed messages, no text from the suite or the agent.
EVAL_SUITE_INVALID_MESSAGE = "the eval run's test suite snapshot is invalid"
EVAL_FAILURES: dict[str, tuple[str, str]] = {
    # code: (status, message)
    "eval_agent_not_found": ("failed", "the agent version (or draft) of the eval run was not found"),
    "eval_suite_mismatch": ("failed", "the eval run's input is not the suite snapshot it was created with"),
    # The agent was archived while the eval run ran: the cases not yet started were stopped (each a
    # result with status `error` and error_code `agent_archived`); unarchive the agent to run it again.
    "eval_agent_archived": ("failed", "the agent was archived during the eval run; its remaining cases were stopped"),
    # Workflow targets (parity round 2): the same two failures for a workflow suite's run.
    "eval_workflow_not_found": ("failed", "the workflow version of the eval run was not found"),
    "eval_workflow_archived": (
        "failed", "the workflow was archived during the eval run; its remaining cases were stopped"
    ),
    DERIVED_RUN_MISMATCH: ("failed", "a case's run id is already used by a different run"),
}


class EvalRunError(Exception):
    """An eval run failed with a known code from EVAL_FAILURES. Pickle-safe (may be raised inside a
    DBOS step): the code is the only constructor argument and the message is built in __str__."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)

    def __str__(self) -> str:
        return EVAL_FAILURES.get(self.code, ("failed", "the eval run failed"))[1]


@dataclass(frozen=True)
class RunFailure:
    status: str  # failed | needs_attention
    code: str  # stable, for logs, spans and alerting
    error_type: str  # the classified exception's class name
    message: str  # stored as runs.error and in the run_failed event
    reason: str | None = None  # a fixed sub-code for run_failed data (AC.4: output_blocked's reason)
    data: dict[str, Any] | None = None  # AC.5: extra run_failed data (limit, value, cause); no text
    # LP.14: about the run, not the step that saw it (the loop tick itself failed, LoopTickFailed):
    # a foreach never collects it as an item's error entry, at any nesting depth. Never in events.
    run_level: bool = False

    @property
    def error(self) -> str:
        return f"{self.error_type}: {self.message}"


def _field(exc: BaseException, name: str) -> str:
    """A spec/platform-supplied identifier stored on the exception, bounded (never its text)."""
    return str(getattr(exc, name, "?"))[:_MAX_FIELD]


def _http_message(exc: BaseException) -> str:
    status = getattr(exc, "status_code", None)
    return f"the model provider returned HTTP {status}" if isinstance(status, int) else "the model provider request failed"


def _unknown_outcome_message(exc: BaseException) -> str:
    message = "a tool's external side effect may or may not have happened; check the external system"
    child = getattr(exc, "child_run_id", None)
    if child is None:
        return message
    return f"{message} (tool '{_field(exc, 'tool_name')}', child run {child})"


# (class, status, code, message) in priority order: the first class found anywhere in the chain wins.
_KNOWN: tuple[tuple[type[BaseException], str, str, Callable[[BaseException], str]], ...] = (
    (
        SideEffectOutcomeUnknown,
        "needs_attention",
        "side_effect_outcome_unknown",
        lambda e: _unknown_outcome_message(e),
    ),
    # A side effect refused before its reservation: nothing was sent, and the run ends as a cancelled one.
    (RunCancelled, "failed", "run_cancelled", lambda e: LOOP_ERROR_MESSAGES["run_cancelled"]),
    (
        ModelNotAllowed,
        "failed",
        "model_not_allowed",
        lambda e: f"model '{_field(e, 'provider')}:{_field(e, 'name')}' is not allowed on this platform",
    ),
    # W2.4: an attached file's blob is gone, over the size cap, or of a type the model cannot take.
    (AttachmentGone, "failed", "attachment_gone", lambda e: "an attached file is no longer available; attach it again"),
    (AttachmentTooLarge, "failed", "attachment_too_large", lambda e: "an attached file is larger than allowed"),
    (
        AttachmentUnsupported,
        "failed",
        "attachment_unsupported",
        lambda e: "the model does not accept an attached file's type",
    ),
    (RequestContextInvalid, "failed", "request_context_invalid", lambda e: REQUEST_CONTEXT_INVALID_MESSAGE),
    (InputBlocked, "failed", "input_blocked", lambda e: INPUT_BLOCKED_MESSAGE),
    (
        OutputBlocked,
        "failed",
        "output_blocked",
        lambda e: SCHEMA_INVALID_AFTER_PROCESSING_MESSAGE
        if getattr(e, "reason", None) == SCHEMA_INVALID_AFTER_PROCESSING
        else OUTPUT_BLOCKED_MESSAGE,
    ),
    (OutputInvalid, "failed", "output_invalid", lambda e: OUTPUT_INVALID_MESSAGE),
    (OutputModeUnsupported, "failed", "output_mode_unsupported", lambda e: OUTPUT_MODE_UNSUPPORTED_MESSAGE),
    (UnknownToolError, "failed", "unknown_tool", lambda e: f"tool '{_field(e, 'tool_id')}' is not registered"),
    (ToolNotAllowedError, "failed", "tool_not_allowed", lambda e: f"tool '{_field(e, 'tool_id')}' is not allowed on this worker"),
    (ToolInputInvalid, "failed", "tool_input_invalid", lambda e: f"the input does not match tool '{_field(e, 'tool_id')}'"),
    (
        McpToolUnavailable,
        "failed",
        "mcp_tool_unavailable",
        lambda e: f"MCP tool '{_field(e, 'server')}/{_field(e, 'tool')}' is unavailable ({_field(e, 'code')})",
    ),
    (RunBudgetExceeded, "failed", "run_budget_exceeded", lambda e: RUN_BUDGET_EXCEEDED_MESSAGE),
    # AGUI.7: the model kept breaking a client tool's schema. Before UnexpectedModelBehavior.
    (ClientToolArgsInvalid, "failed", "client_tool_args_invalid", lambda e: CLIENT_TOOL_ARGS_INVALID_MESSAGE),
    # AC.11: an eval run's snapshot that does not validate, and its other fixed failures.
    (EvalSuiteInvalid, "failed", "eval_suite_invalid", lambda e: EVAL_SUITE_INVALID_MESSAGE),
    # AC.5: every model of a fallback chain failed. Before ModelHTTPError, its members.
    (FallbackExceptionGroup, "failed", "fallback_exhausted", lambda e: FALLBACK_EXHAUSTED_MESSAGE),
    (ModelRequestTimeout, "failed", MODEL_TIMEOUT, lambda e: MODEL_TIMEOUT_MESSAGE),
    (ModelHTTPError, "failed", "model_http_error", _http_message),
    (ModelAPIError, "failed", "model_api_error", lambda e: "the model provider request failed"),
    (UsageLimitExceeded, "failed", "usage_limit_exceeded", lambda e: USAGE_LIMIT_MESSAGE),
    (ToolCallRepeated, "failed", "tool_call_repeated", lambda e: str(e)),
    (UnexpectedModelBehavior, "failed", "unexpected_model_behavior", lambda e: "the model responded in an unexpected way"),
)


def _chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    stack = [exc]
    while stack:
        cur = stack.pop(0)
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        yield cur
        if isinstance(cur, BaseExceptionGroup):
            stack.extend(cur.exceptions)
        attempts = getattr(cur, "errors", None)  # DBOSMaxStepRetriesExceeded: one per attempt
        if isinstance(attempts, list):
            stack.extend(reversed([a for a in attempts if isinstance(a, BaseException)]))  # latest first
        for linked in (cur.__cause__, cur.__context__):
            if linked is not None:
                stack.append(linked)


# The provider client's own timeouts (EAP_MODEL_REQUEST_TIMEOUT_S between chunks): raised bare while a stream is
# read, or wrapped in a ModelAPIError. By name: no client library is imported for it.
_CLIENT_TIMEOUTS = frozenset({"APITimeoutError", "ReadTimeout"})


def is_model_timeout(exc: BaseException) -> bool:
    """Whether a model request failed because the provider was silent for too long."""
    return any(isinstance(c, ModelRequestTimeout) or type(c).__name__ in _CLIENT_TIMEOUTS for c in _chain(exc))


def classify(exc: BaseException) -> RunFailure:
    if isinstance(exc, LoopTickFailed):
        # Only the exception itself (raised in workflow code, never inside a step): an unrelated
        # error that merely has a tick failure in its context is classified on its own.
        cause = exc.__cause__
        base = classify(cause) if cause is not None else RunFailure(
            "failed", "internal_error", "LoopTickFailed", "the run failed with an internal error"
        )
        return replace(base, run_level=True)
    chain = list(_chain(exc))
    for cur in chain:
        # LoopItemsError (eap_worker.workflow_eval, a foreach's `items`): its `.code` is
        # `loop_items_not_list` or `loop_items_exceeded`, a step failure like WorkflowStepError's.
        if isinstance(cur, WorkflowStepError) or type(cur).__name__ in ("WorkflowStepError", "LoopItemsError"):
            return _workflow_failure(cur)
    for cur in chain:
        if isinstance(cur, EvalRunError) or type(cur).__name__ == "EvalRunError":
            code = str(getattr(cur, "code", "internal_error"))[:_MAX_FIELD]
            status, message = EVAL_FAILURES.get(code, ("failed", "the eval run failed"))
            return RunFailure(status, code, "EvalRunError", message)
    if is_model_timeout(exc) and not any(isinstance(c, FallbackExceptionGroup) for c in chain):
        timed_out = next(c for c in chain if isinstance(c, ModelRequestTimeout) or type(c).__name__ in _CLIENT_TIMEOUTS)
        return RunFailure("failed", MODEL_TIMEOUT, exception_type(timed_out), MODEL_TIMEOUT_MESSAGE)
    for cls, status, code, message in _KNOWN:
        for cur in chain:
            # By name too: a step's recorded exception may come back as a re-created class.
            if isinstance(cur, cls) or type(cur).__name__ == cls.__name__:
                return RunFailure(status, code, exception_type(cur), message(cur), _reason(cur), _data(code, cur))
    return RunFailure("failed", "internal_error", exception_type(exc), "the run failed with an internal error")


def _data(code: str, exc: BaseException) -> dict[str, Any] | None:
    """The run_failed data a code carries (AC.5), built from structured fields only."""
    if code == "side_effect_outcome_unknown" and getattr(exc, "child_run_id", None) is not None:
        return {"tool_name": _field(exc, "tool_name"), "child_run_id": _field(exc, "child_run_id")}
    if code == "usage_limit_exceeded":
        return usage_limit_data(exc)
    if code == "run_budget_exceeded":
        return budget_data(exc)
    if code == "output_blocked":
        phase, index = getattr(exc, "phase", None), getattr(exc, "index", None)
        if phase in ("stream", "output") and type(index) is int and index >= 0:
            return {"processor_phase": phase, "processor_index": index}
    if code == "fallback_exhausted":
        data: dict[str, Any] = {"cause": _first_member_code(exc)}
        described = getattr(exc, "eap_fallback", None)
        if isinstance(described, dict):  # describe_fallback_exhausted (AC.17): no text, only ids
            data.update(described)
        return data
    return None


def describe_fallback_exhausted(exc: BaseException, chain: Sequence[str], model_request: int) -> None:
    """AC.17: give a FallbackExceptionGroup (every model of the chain failed on model request n) the
    run_failed fields the trace shows as attempt spans: `{model_request, failed_attempts: [{model_id,
    outcome, error_type, http_status?, timestamp?, duration_ms?}]}`. Built from structured fields only
    (the exception class, its HTTP status, the attempt's timing), never the provider's error text, as
    pricing.fallback_usage does for a request that fell back. Uses the group's `attempts` when it
    carries them (they have timing), else its member exceptions; a group nested in another exception
    is found by its chain. Pure and called in workflow code on the recorded exception."""
    from eap_worker.pricing import _error_type, _http_status, attempt_model_id

    group = next((c for c in _chain(exc) if type(c).__name__ == FallbackExceptionGroup.__name__), None)
    if group is None or len(chain) < 2:
        return
    attempts = list(getattr(group, "attempts", None) or ())
    entries: list[dict[str, Any]] = []
    if attempts:
        for k, attempt in enumerate(attempts):
            error = getattr(attempt, "error", None)
            entry: dict[str, Any] = {
                "model_id": attempt_model_id(chain, k, getattr(attempt, "model_name", None)),
                "outcome": getattr(attempt, "outcome", "error"),
                "error_type": _error_type(error),
            }
            status = _http_status(error)
            if status is not None:
                entry["http_status"] = status
            started = getattr(attempt, "timestamp", None)
            took = getattr(attempt, "duration", None)
            if started is not None and took is not None:
                entry["timestamp"] = started.isoformat()
                entry["duration_ms"] = int(took.total_seconds() * 1000)
            entries.append(entry)
    else:
        for k, member in enumerate(getattr(group, "exceptions", ()) or ()):
            entry = {
                "model_id": attempt_model_id(chain, k, getattr(member, "model_name", None)),
                "outcome": "error",
                "error_type": exception_type(member),
            }
            status = getattr(member, "status_code", None)
            if isinstance(status, int) and not isinstance(status, bool):
                entry["http_status"] = status
            entries.append(entry)
    try:
        group.eap_fallback = {"model_request": int(model_request), "failed_attempts": entries}  # type: ignore[attr-defined]
    except AttributeError:  # pragma: no cover - exception classes accept attributes
        pass


def _first_member_code(exc: BaseException) -> str:
    """A FallbackExceptionGroup's cause: the code its first member classifies as."""
    members = getattr(exc, "exceptions", ()) or ()
    if not members:
        return "internal_error"
    return classify(members[0]).code


def _reason(exc: BaseException) -> str | None:
    """A known fixed reason code carried by the exception (never free text)."""
    reason = getattr(exc, "reason", None)
    return reason if reason == SCHEMA_INVALID_AFTER_PROCESSING else None


def native_output_unsupported(exc: BaseException) -> bool:
    """Whether Pydantic AI refused NativeOutput for the run's model anywhere in the exception chain
    (also inside DBOS's step-retry wrapper: the refusal happens in the model request step)."""
    return any(
        (isinstance(cur, UserError) or type(cur).__name__ == "UserError") and _NATIVE_UNSUPPORTED in str(cur)
        for cur in _chain(exc)
    )


def _workflow_failure(exc: BaseException) -> RunFailure:
    code = str(getattr(exc, "code", "internal_error"))[:_MAX_FIELD]
    status, message = WORKFLOW_FAILURES.get(code, ("failed", "the workflow step failed"))
    status = getattr(exc, "status", None) or status
    error = getattr(exc, "error", None)
    if error:  # a child run's stored error: already "<Type>: <fixed message>"
        error_type, _, message = str(error).partition(": ")
        return RunFailure(status, code, error_type[:_MAX_FIELD], message[:500])
    return RunFailure(status, code, "WorkflowStepError", message)


__all__ = [
    "CLIENT_TOOL_ARGS_INVALID_MESSAGE",
    "describe_fallback_exhausted",
    "EVAL_FAILURES",
    "EVAL_SUITE_INVALID_MESSAGE",
    "EvalRunError",
    "INPUT_BLOCKED_MESSAGE",
    "OUTPUT_BLOCKED_MESSAGE",
    "OUTPUT_INVALID_MESSAGE",
    "OUTPUT_MODE_UNSUPPORTED_MESSAGE",
    "FALLBACK_EXHAUSTED_MESSAGE",
    "RUN_BUDGET_EXCEEDED_MESSAGE",
    "USAGE_LIMIT_MESSAGE",
    "SCHEMA_INVALID_AFTER_PROCESSING",
    "SCHEMA_INVALID_AFTER_PROCESSING_MESSAGE",
    "REQUEST_CONTEXT_INVALID_MESSAGE",
    "WORKFLOW_FAILURES",
    "InputBlocked",
    "OutputBlocked",
    "OutputModeUnsupported",
    "RequestContextInvalid",
    "LoopTickFailed",
    "RunFailure",
    "ToolInputInvalid",
    "WorkflowStepError",
    "check_token_limits",
    "classify",
    "describe_usage_limit",
    "token_limit_breach",
    "native_output_unsupported",
    "usage_limit_data",
]
