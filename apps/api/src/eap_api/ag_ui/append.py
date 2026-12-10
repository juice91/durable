"""The body of `POST /ag-ui/agents/{agent_id}/threads/{threadId}/messages`: messages added without running the agent.

`{appendId, source, messages: [{id, role, content}], resourceId?}`. Roles are `user` and `assistant`, in any order;
content is text, kept verbatim. `tool` messages (`toolCallId`, `content` or `error`), before every other message,
answer the client tool calls the thread's history ends with. Unknown keys are refused (the body is ours).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from fastapi import status
from pydantic import ValidationError

from eap_api.ag_ui.input import (
    BODY_INVALID,
    INPUT_TOO_LARGE,
    MESSAGE_INVALID,
    RESOURCE_ID_INVALID,
    TOOL_RESULT_DUPLICATE,
    TOOL_RESULT_INVALID,
    AgUiInputError,
    _external_id,
    _from_validation,
    _text_content,
    _unprocessable,
    _derived,
)
from eap_schemas.client_tools import AgUiRunOptions, ClientToolResult

MAX_APPEND_MESSAGES = 100
MAX_APPEND_CONTENT_BYTES = 64 * 1024

_APPEND_ID = re.compile(r"^[\x20-\x7e]{1,256}$")
_SOURCE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_BODY_KEYS = frozenset({"appendId", "source", "messages", "resourceId"})
_TEXT_KEYS = frozenset({"id", "role", "content"})
_TOOL_KEYS = frozenset({"id", "role", "toolCallId", "content", "error"})


@dataclass(frozen=True)
class AppendInput:
    append_id: str
    source: str
    messages: tuple[tuple[str, str, str], ...]  # (id, "user" | "assistant", content)
    tool_results: tuple[ClientToolResult, ...]
    options: AgUiRunOptions  # only resourceId, checked like a run's

    def fingerprint(self) -> str:
        canonical = {
            "source": self.source,
            "messages": [list(m) for m in self.messages],
            "toolResults": [[r.tool_call_id, r.content, r.error] for r in self.tool_results],
            "resourceId": self.options.resource_id,
        }
        text = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


def derive_append_run_id(tenant_id: str, agent_id: str, conversation_id: str, append_id: str) -> str:
    """The turn an append writes: one per conversation and appendId."""
    return str(_derived("agent_append", tenant_id, str(agent_id), conversation_id, append_id))


def parse_append(body: Any) -> AppendInput:
    """The body, or 422 / 413 (`AgUiInputError`; no value of the request in the error)."""
    if not isinstance(body, dict) or set(body) - _BODY_KEYS:
        raise _unprocessable(BODY_INVALID, [], "the body must be an object of appendId, source, messages and resourceId")
    append_id = body.get("appendId")
    if not isinstance(append_id, str) or _APPEND_ID.match(append_id) is None:
        raise _unprocessable(BODY_INVALID, ["appendId"], "appendId must be 1 to 256 printable ASCII characters")
    source = body.get("source")
    if not isinstance(source, str) or _SOURCE.match(source) is None:
        raise _unprocessable(
            BODY_INVALID, ["source"], "source must be 1 to 32 characters of a-z, 0-9, '_' or '-', starting with a letter"
        )
    try:
        options = AgUiRunOptions.model_validate({"resourceId": body.get("resourceId")})
    except ValidationError:
        raise _unprocessable(RESOURCE_ID_INVALID, ["resourceId"], "resourceId is not a valid resource id") from None
    raw = body.get("messages")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_APPEND_MESSAGES:
        raise _unprocessable(MESSAGE_INVALID, ["messages"], f"messages must hold 1 to {MAX_APPEND_MESSAGES} messages")
    messages: list[tuple[str, str, str]] = []
    results: list[ClientToolResult] = []
    ids: set[str] = set()
    size = 0
    for i, message in enumerate(raw):
        loc: list[str | int] = ["messages", i]
        if not isinstance(message, dict):
            raise _unprocessable(MESSAGE_INVALID, loc, "a message must be an object")
        role = message.get("role")
        if role not in ("user", "assistant", "tool"):
            raise _unprocessable(MESSAGE_INVALID, [*loc, "role"], "role must be user, assistant or tool")
        if set(message) - (_TOOL_KEYS if role == "tool" else _TEXT_KEYS):
            raise _unprocessable(MESSAGE_INVALID, loc, "the message has a key this route does not take")
        message_id = _external_id(message.get("id"), [*loc, "id"], MESSAGE_INVALID)
        if message_id in ids:
            raise _unprocessable(MESSAGE_INVALID, [*loc, "id"], "message ids must be unique")
        ids.add(message_id)
        content = _text_content(message.get("content"), [*loc, "content"], allow_none=role == "tool")
        error = message.get("error")
        size += len(content.encode("utf-8")) + (len(error.encode("utf-8")) if isinstance(error, str) else 0)
        if size > MAX_APPEND_CONTENT_BYTES:
            raise AgUiInputError(
                status.HTTP_413_CONTENT_TOO_LARGE, INPUT_TOO_LARGE, ["messages"],
                f"the content of all messages must be at most {MAX_APPEND_CONTENT_BYTES} bytes in UTF-8",
            )
        if role != "tool":
            if not content.strip():
                raise _unprocessable(MESSAGE_INVALID, [*loc, "content"], "content must not be blank")
            messages.append((message_id, role, content))
            continue
        if messages:
            raise _unprocessable(TOOL_RESULT_INVALID, loc, "tool messages must come before every other message")
        try:
            result = ClientToolResult(tool_call_id=message.get("toolCallId"), content=content, error=error)
        except ValidationError as exc:
            raise _from_validation(exc, loc, TOOL_RESULT_INVALID) from None
        if any(r.tool_call_id == result.tool_call_id for r in results):
            raise _unprocessable(TOOL_RESULT_DUPLICATE, [*loc, "toolCallId"], "a tool call may be answered only once")
        results.append(result)
    if not messages:
        raise _unprocessable(MESSAGE_INVALID, ["messages"], "at least one user or assistant message is needed")
    return AppendInput(append_id, source, tuple(messages), tuple(results), options)
