"""The supervision-facts block of an agent that lists `workflows.manage` (docs/agents/supervision.md, "What a Bot is
told"): appended to its instructions at run time, never stored in `runs.messages`.

Unlike the built-in Architect's platform-facts block (`eap_worker.system_context`) there is no step and no recording: the
text is a pure function of the installed `eap_schemas` (`eap_schemas.supervision_facts`), so every (re)execution of one
worker image renders the same bytes, with no network and no database. A deploy that changes the text changes the layout
record's fingerprint (the module is reachable from the workflow) and has to declare it (`eap_worker.layout`). An agent
that gets both blocks (the Architect with `workflows.manage`) has the platform-facts block first.
"""

from __future__ import annotations

import re
from typing import Any

from eap_schemas.supervision_facts import (
    BLOCK_CLOSE,
    BLOCK_OPEN_PREFIX,
    render_supervision_facts,
    wants_supervision_facts,
)


def wants(spec: Any) -> bool:
    return wants_supervision_facts(getattr(spec, "tools", None))


def instructions_with_supervision_facts(base: str, spec: Any) -> str:
    if not wants(spec):
        return base
    block = render_supervision_facts().text
    return f"{base}\n\n{block}" if base else block


_BLOCK_RE = re.compile(r"(?:\n\n)?" + re.escape(BLOCK_OPEN_PREFIX) + r".*?" + re.escape(BLOCK_CLOSE), re.DOTALL)


def strip_supervision_facts_messages(messages: Any) -> Any:
    """Stored messages with the block removed from every request's `instructions` (history keeps the base only)."""
    if not isinstance(messages, list):
        return messages
    out: list[Any] = []
    for message in messages:
        if isinstance(message, dict) and message.get("kind") == "request" and isinstance(message.get("instructions"), str):
            stripped = _BLOCK_RE.sub("", message["instructions"])
            if stripped != message["instructions"]:
                message = {**message, "instructions": stripped or None}
        out.append(message)
    return out


__all__ = ["instructions_with_supervision_facts", "strip_supervision_facts_messages", "wants"]
