"""An AG-UI turn's free-form client context in the agent run (`eap_schemas.client_context`).

The API records the entries on the run (`runs.client_context`); `eap.start_run` returns them in its
recorded output, so a recovered run renders the same block. The block goes into this turn's **user
prompt**, before the user's text (never into the instructions), and is taken out of the messages
the run stores: the next turn's history holds what the user said, and its own context only. It is
as untrusted as the user's message, so the agent's input processors run on its text first
(eap_worker.workflow), under keys ending `CONTEXT_KEY_SUFFIX`; the block holds their output.
"""

from __future__ import annotations

from typing import Any

SEPARATOR = "\n\n"
# Ends the processor event keys and moderation usage keys of the page context's input chain.
CONTEXT_KEY_SUFFIX = ":context"


def with_client_context(prompt: Any, block: str) -> Any:
    """The turn's user prompt (a string, a list of prompt parts, or None for a turn of client tool
    results only) with the block first."""
    if not block:
        return prompt
    if prompt is None:
        return block
    if isinstance(prompt, str):
        return f"{block}{SEPARATOR}{prompt}"
    return [block, *prompt]


def _without(content: Any, block: str) -> tuple[bool, Any]:
    """(whether `content` started with the block, the content without it; None when nothing is left)."""
    if content == block:
        return True, None
    if isinstance(content, str) and content.startswith(block + SEPARATOR):
        return True, content[len(block) + len(SEPARATOR):]
    if isinstance(content, list) and content and content[0] == block:
        return True, content[1:]
    return False, content


def strip_client_context(messages: list[dict[str, Any]], block: str) -> list[dict[str, Any]]:
    """A run's new messages (JSON) without the block `with_client_context` put in its user prompt:
    only the first user prompt starting with exactly that block changes."""
    if not block:
        return messages
    out = list(messages)
    for i, message in enumerate(out):
        if message.get("kind") != "request":
            continue
        parts = list(message.get("parts", []))
        for j, part in enumerate(parts):
            if part.get("part_kind") != "user-prompt":
                continue
            found, content = _without(part.get("content"), block)
            if found:
                if content is None:
                    del parts[j]
                else:
                    parts[j] = {**part, "content": content}
                out[i] = {**message, "parts": parts}
                return out
    return out


__all__ = ["CONTEXT_KEY_SUFFIX", "strip_client_context", "with_client_context"]
