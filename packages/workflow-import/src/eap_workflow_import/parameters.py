"""The parameters of the nodes that stay open, made safe to keep: what the Architect later reads to finish an import.

Credential blocks are never part of a node's parameters here. On top of the cleaner's own removals (secret shapes,
stored-secret references, e-mail addresses), anything under a field whose name says it carries a credential is removed,
as are webhook paths, instance ids and long opaque strings that may be a token no pattern knows. Everything is data:
`{{` cannot form a placeholder and `$` marker keys lose their `$`. Pattern detection is incomplete, so a reader treats
the result as untrusted text. Bounded per item and in total."""

from __future__ import annotations

import json
import re
from typing import Any

from eap_workflow_import.clean import Cleaner, sensitive_name

REMOVED = "[removed]"
MAX_ITEM_BYTES = 2000
MAX_TOTAL_BYTES = 24_000
_MAX_STRING = 600
# Fields that name a place the file's own system listens at, or that system's records.
_DROPPED = frozenset({"credentials", "webhookid", "webhookpath", "webhookurl", "path", "instanceid", "pindata",
                      "workflowid", "teamid", "workspaceid", "accountid"})
# A run of 24 or more token characters with a digit in it: an opaque id or a token no pattern recognises.
_OPAQUE = re.compile(r"(?<![A-Za-z0-9_-])(?=[A-Za-z_-]*[0-9])[A-Za-z0-9_-]{24,}(?![A-Za-z0-9_-])")
_URL = re.compile(r"https?://[^\s\"'<>]+")
_LINE = re.compile(r"(?m)^(\s*([A-Za-z0-9_.-]{1,64})\s*[:=])[^\n]+$")


def _flat(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _text(cleaner: Cleaner, value: str) -> str:
    def address(match: re.Match[str]) -> str:
        return cleaner.url(match.group(0))[0]

    def line(match: re.Match[str]) -> str:  # "Authorization: x", one per line (Dify) or in code
        return f"{match.group(1)} {REMOVED}" if sensitive_name(match.group(2)) else match.group(0)

    found = _URL.sub(address, value[: _MAX_STRING * 4])
    found = cleaner.literal(_LINE.sub(line, found), _MAX_STRING)
    return _OPAQUE.sub(REMOVED, found)


def _clean(cleaner: Cleaner, value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return None
    if isinstance(value, str):
        return _text(cleaner, value)
    if isinstance(value, dict):
        named = value.get("name", value.get("key"))
        hidden = isinstance(named, str) and sensitive_name(named)
        out: dict[str, Any] = {}
        for key, item in list(value.items())[:60]:
            if _flat(str(key)) in _DROPPED:
                continue
            secret = sensitive_name(str(key)) and str(key) not in ("name", "key")
            if (secret or (hidden and key == "value")) and item not in (None, "", [], {}) and not isinstance(item, bool):
                out[cleaner.key(key)] = REMOVED
            else:
                out[cleaner.key(key)] = _clean(cleaner, item, depth + 1)
        return out
    if isinstance(value, list):
        return [_clean(cleaner, v, depth + 1) for v in value[:30]]
    return cleaner.value(value)


def safe_parameters(raw: Any) -> dict[str, Any]:
    """One node's parameters as they may be kept, at most MAX_ITEM_BYTES of JSON."""
    found = _clean(Cleaner(lambda _code: None), raw if isinstance(raw, dict) else {})
    while found and len(json.dumps(found, ensure_ascii=False).encode()) > MAX_ITEM_BYTES:
        largest = max(found, key=lambda k: len(json.dumps(found[k], ensure_ascii=False)))
        if found[largest] == "[too long]":
            del found[largest]
        else:
            found[largest] = "[too long]"
    return found


__all__ = ["MAX_ITEM_BYTES", "MAX_TOTAL_BYTES", "REMOVED", "safe_parameters"]
