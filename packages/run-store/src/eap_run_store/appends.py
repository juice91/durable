"""Messages added to a conversation without running the agent (0069): what `RunStore.append_messages` stores.

An append is one completed turn of the conversation, marked by `runs.appended`, with the messages as Pydantic AI
ModelMessage JSON (one per message, so the ids line up by position). History, clone and delete treat it as any turn;
run lists, metrics and every other place that counts runs leave it out (`runs.appended IS NULL`). Built as plain JSON:
this package imports no agent code.

`runs.appended`:
    append_id         the caller's idempotency key
    source            where the messages came from, e.g. `voice`
    fingerprint       of the request: the same key with another request is refused
    message_ids       the ids of `runs.messages`, in order
    user_message_ids  the user messages among them (a later run that re-sends one does not run it)
    tool_call_ids     the pending client tool calls this append answered (their returns are stored in the turn that
                      made the calls, so a history limit never separates a call from its return)
    received          how many messages the request held
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

APPEND_SEPARATOR = "\n\n"  # between the texts joined into runs.input and runs.output


@dataclass(frozen=True)
class AppendedMessage:
    id: str
    role: str  # "user" or "assistant"
    content: str


@dataclass(frozen=True)
class AppendedToolResult:
    tool_call_id: str
    content: str = ""
    error: str | None = None


@dataclass(frozen=True)
class AppendWrite:
    run_id: str  # derived from the conversation and append_id, so a retry finds the turn
    append_id: str
    source: str
    fingerprint: str
    messages: tuple[AppendedMessage, ...]
    tool_results: tuple[AppendedToolResult, ...] = ()


class AppendIdConflict(Exception):
    """The append_id was already used with a different request."""


class ClientToolCallsPending(Exception):
    """The history ends with client tool calls that wait for results this append does not carry."""

    def __init__(self, tool_call_ids: Sequence[str]) -> None:
        super().__init__("client tool calls are pending")
        self.tool_call_ids = tuple(tool_call_ids)


class ClientToolResultNotPending(Exception):
    """A result for a client tool call that does not wait for one."""


def _joined(messages: Sequence[AppendedMessage], role: str) -> str:
    return APPEND_SEPARATOR.join(m.content for m in messages if m.role == role)


def input_text(write: AppendWrite) -> str:
    return _joined(write.messages, "user")


def output_text(write: AppendWrite) -> str:
    return _joined(write.messages, "assistant")


def marker(write: AppendWrite) -> dict[str, Any]:
    return {
        "append_id": write.append_id,
        "source": write.source,
        "fingerprint": write.fingerprint,
        "message_ids": [m.id for m in write.messages],
        "user_message_ids": [m.id for m in write.messages if m.role == "user"],
        "tool_call_ids": [r.tool_call_id for r in write.tool_results],
        "received": len(write.messages) + len(write.tool_results),
    }


def model_messages(messages: Sequence[AppendedMessage], at: datetime) -> list[dict[str, Any]]:
    """The messages as Pydantic AI ModelMessage JSON."""
    stamp = at.isoformat()
    return [
        {"kind": "request", "parts": [{"part_kind": "user-prompt", "content": m.content, "timestamp": stamp}]}
        if m.role == "user"
        else {"kind": "response", "parts": [{"part_kind": "text", "content": m.content}], "timestamp": stamp}
        for m in messages
    ]


def tool_return_request(
    results: Sequence[AppendedToolResult], tool_names: Mapping[str, str | None], at: datetime
) -> dict[str, Any]:
    """The ModelRequest that answers a turn's pending client calls, as the worker would have recorded it."""
    stamp = at.isoformat()
    return {
        "kind": "request",
        "parts": [
            {
                "part_kind": "retry-prompt" if r.error else "tool-return",
                "tool_name": tool_names.get(r.tool_call_id) or "unknown",
                "tool_call_id": r.tool_call_id,
                "content": r.error or r.content,
                "timestamp": stamp,
            }
            for r in results
        ],
    }
