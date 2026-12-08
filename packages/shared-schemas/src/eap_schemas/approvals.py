"""Per-tool approval policy (agent capabilities milestone, AC.1).

`AgentSpec.approvals: ApprovalPolicy | None`. Each entry of `tools` names a tool of the same spec:
a built-in tool id from `spec.tools` (`tickets.create`) or `"<server>/<tool>"` for an entry of
`spec.mcp_tools`. AgentSpec checks that every entry names one of its tools; platform tools
(`retrieve`, `update_working_memory`) and the output tool `final_result` can never require approval.

When the model calls a gated tool, the run waits durably for a decision (the worker, AC.6). A
timeout counts as a denial. `timeout_hours` defaults to 24; an hour is EAP_WORKFLOW_HOUR_SECONDS.
No I/O.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Tuple

from pydantic import Field, field_validator

from eap_schemas._omit import OmitNoneModel

DEFAULT_APPROVAL_TIMEOUT_HOURS = 24
MAX_APPROVAL_TIMEOUT_HOURS = 168
MAX_APPROVAL_TOOLS = 64
# "<server>/<tool>": McpToolRef caps a server name at 100 and a tool name at 128 characters.
MAX_APPROVAL_REF_CHARS = 100 + 1 + 128
MAX_APPROVAL_COMMENT_CHARS = 500

DENIED_MESSAGE = "The user denied this tool call."
TIMED_OUT_MESSAGE = "No one approved this tool call in time; it was not run."
EVAL_DENIED_MESSAGE = "Tool approval is not available during evaluation."
# A gated call that was never put to a person because it could not succeed: the code of the tool error the model
# reads, and the type of the call's outcome in the worker.
WOULD_BE_REFUSED = "would_be_refused"
_REFUSED_PREFIX = '{"error": {"code": "would_be_refused"'


class ApprovalPolicy(OmitNoneModel):
    """Tools of the spec that need a person's approval before each call."""

    tools: Tuple[Annotated[str, Field(min_length=1, max_length=MAX_APPROVAL_REF_CHARS)], ...] = Field(
        min_length=1,
        max_length=MAX_APPROVAL_TOOLS,
        description='Built-in tool ids from `tools`, or "<server>/<tool>" from `mcp_tools`',
    )
    timeout_hours: int | None = Field(default=None, ge=1, le=MAX_APPROVAL_TIMEOUT_HOURS)

    @field_validator("tools")
    @classmethod
    def _unique(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        seen: set[str] = set()
        for ref in v:
            if ref in seen:
                raise ValueError(f"duplicate approval tool: {ref}")
            seen.add(ref)
        return v

    def effective_timeout_hours(self) -> int:
        return self.timeout_hours if self.timeout_hours is not None else DEFAULT_APPROVAL_TIMEOUT_HOURS


def denial_message(comment: str | None = None) -> str:
    """The model-visible message for a denied call, with the approver's comment when given."""
    if comment:
        return f"{DENIED_MESSAGE} Comment: {comment}"
    return DENIED_MESSAGE


def refused_tool_message(refusal: dict[str, Any]) -> str:
    """The model-visible tool error (JSON) of a call that raised no approval card. `refusal` is
    `{code, message, fix}`: why it would be refused and what to do about it."""
    reason = str(refusal.get("message") or "").rstrip()
    reason += "" if reason.endswith((".", "!", "?")) else "."
    message = (
        "This call would be refused, so no approval was asked for and nothing changed. "
        f"Reason: {reason} Fix: {refusal.get('fix') or ''}"
    ).rstrip()
    error = {"code": WOULD_BE_REFUSED, "message": message, "reason_code": refusal.get("code")}
    return json.dumps({"error": error}, ensure_ascii=False)


def refused_tool_error(content: Any) -> dict[str, Any] | None:
    """The error of a `refused_tool_message`, or None for any other tool result (a person's denial starts with
    DENIED_MESSAGE, so a comment that quotes one is not mistaken for it)."""
    if not isinstance(content, str) or not content.startswith(_REFUSED_PREFIX):
        return None
    try:
        return json.loads(content)["error"]
    except (ValueError, KeyError):
        return None


__all__ = [
    "ApprovalPolicy",
    "DEFAULT_APPROVAL_TIMEOUT_HOURS",
    "DENIED_MESSAGE",
    "EVAL_DENIED_MESSAGE",
    "MAX_APPROVAL_COMMENT_CHARS",
    "MAX_APPROVAL_REF_CHARS",
    "MAX_APPROVAL_TIMEOUT_HOURS",
    "MAX_APPROVAL_TOOLS",
    "TIMED_OUT_MESSAGE",
    "WOULD_BE_REFUSED",
    "denial_message",
    "refused_tool_error",
    "refused_tool_message",
]
