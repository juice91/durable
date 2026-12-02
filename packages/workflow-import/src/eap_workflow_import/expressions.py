"""Values of a source file as step values. A plain path reference becomes `$ref`, text mixed with references becomes
`$template`; anything else is `Unsupported`. No expression is evaluated or translated into anything that is."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from eap_workflow_import.clean import Cleaner, sensitive_name

SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_PATH = 12
_PRIVATE_IN_URL = re.compile(
    r"(?i)([?&](?:api[_-]?key|apikey|token|access_token|key|secret|client_secret|password|sig|signature)=)[^&#{}\s]+"
)
_USERINFO = re.compile(r"(?i)(https?://)[^/@\s{}]+@")


class Unsupported(Exception):
    """The node cannot be converted; `code` is the open item it becomes."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_path(path: list[str]) -> list[str]:
    if len(path) > MAX_PATH or not all(SEGMENT.fullmatch(p) for p in path):
        raise Unsupported("unreadable_reference")
    return path


Part = tuple[bool, Any]  # (is a value, the literal text or the value)


def join(clean: Cleaner, parts: list[Part]) -> Any:
    """Literal text and values as one step value."""
    values = [v for is_value, v in parts if is_value]
    if not values:
        return clean.literal("".join(str(v) for _, v in parts), mark=True)
    if len(values) == 1 and all(is_value or not str(v).strip() for is_value, v in parts):
        return values[0]
    text = ""
    for is_value, value in parts:
        if not is_value:
            text += clean.literal(str(value), mark=True)
        elif isinstance(value, dict) and "$ref" in value:
            text += "{{ " + value["$ref"] + " }}"
        elif isinstance(value, (str, int, float, bool)):
            text += clean.literal(str(value), mark=True)
        else:
            raise Unsupported("js_expression")
    return {"$template": text}


def clean_url(clean: Cleaner, text: str) -> str:
    """The literal part of an address without userinfo or credential parameters."""
    stripped = _PRIVATE_IN_URL.sub(r"\1removed", _USERINFO.sub(r"\1", text))
    if stripped != text:
        clean._note("literal_secret")
    return stripped


def json_template(
    clean: Cleaner, text: str, split: Callable[[str], list[Part]],
    secret: Callable[[str, str | None], str] | None = None,
) -> Any:
    """A JSON document written as text with placeholders: parsed, then each placeholder becomes a reference. `split`
    cuts the text into literal parts and translated values. With `secret` (a request body), the text of a credential
    field becomes what `secret(field, the file's literal or None)` answers, before anything else reads it."""
    marked, found = "", {}
    quoted = escaped = False
    for is_value, value in split(text):
        if is_value:
            marker = f"__import_value_{len(found)}__"
            found[marker] = (value, not quoted)
            marked += marker if quoted else f'"{marker}"'
            continue
        for char in str(value):
            if escaped:
                escaped = False
            elif char == "\\" and quoted:
                escaped = True
            elif char == '"':
                quoted = not quoted
        marked += str(value)
    try:
        document = json.loads(marked)
    except (ValueError, RecursionError):
        raise Unsupported("js_expression" if found else "unmapped_node") from None

    def fill(node: Any, depth: int = 0) -> Any:
        if depth > 24:
            raise Unsupported("unmapped_node")
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                name = clean.key(k)
                private = secret is not None and sensitive_name(name)
                if private and isinstance(v, str) and v and not any(marker in v for marker in found):
                    out[name] = secret(name, v)
                    continue
                filled = fill(v, depth + 1)
                out[name] = secret(name, None) if private and isinstance(filled, str) and filled else filled
            return out
        if isinstance(node, list):
            return [fill(v, depth + 1) for v in node]
        if isinstance(node, str):
            if node in found:
                value, bare = found[node]
                if not bare and isinstance(value, dict) and "$ref" in value:
                    return {"$template": "{{ " + value["$ref"] + " }}"}
                return value
            pieces = re.split(r"(__import_value_\d+__)", node)
            if len(pieces) == 1:
                return clean.literal(node, mark=True)
            return join(clean, [(True, found[p][0]) if p in found else (False, p) for p in pieces])
        return clean.value(node, mark=True)

    return fill(document)
