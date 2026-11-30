"""Which names carry a credential: one rule for every place that masks or drops values by name (recorded tool
input, run values read back by platform tools, source configs, telemetry, managed MCP server logs and flags).
Pure standard library, no imports of its own.

This file is kept identical at `eap_secrets/sensitive.py` and `eap_mcp_runtime/sensitive.py` (the runtime
adapter may import no platform code): change both; a test fails when they differ."""

from __future__ import annotations

import re

__all__ = ["SENSITIVE_NAMES", "is_sensitive_key", "mask_log_text"]

# Regular-expression fragments, matched case-insensitively. `is_sensitive_key` finds them anywhere in a name;
# telemetry (eap_observability) builds its stricter patterns, which need a word boundary on both sides, from the
# same list - hence the compounds written without a separator.
SENSITIVE_NAMES: tuple[str, ...] = (
    "authorization",  # also proxy-authorization
    "cookie",  # also set-cookie
    r"api[_-]?key",  # also x-api-key, *-api-key
    r"access[_-]?key",
    r"private[_-]?key",
    "password",
    "passwd",
    "pwd",
    r"client[_-]?secret",
    "secret",
    r"access[_-]?token",
    r"refresh[_-]?token",
    r"id[_-]?token",
    r"auth[_-]?token",
    "token",
    "bearer",
    "credentials?",
    "jwt",
)
_ANYWHERE = re.compile("|".join(SENSITIVE_NAMES), re.IGNORECASE)


def is_sensitive_key(name: str) -> bool:
    """Whether the value under a header or field called `name` is to be hidden."""
    lowered = name.lower()
    # "api" and "key" apart from each other too: `ocp-apim-subscription-key`.
    return _ANYWHERE.search(lowered) is not None or ("api" in lowered and "key" in lowered)


# A name and what separates it from a value on the same line: `name=`, `name: `, `"name": `, `--name `.
_NAMED = re.compile(
    r"""(?<![A-Za-z0-9_.-])(?P<name>[A-Za-z0-9_.-]+)(?P<separator>["']?[ \t]*[:=][ \t]*|[ \t]+)"""
)
# The value after it: an authorization scheme stays, a quoted value goes whole.
_VALUE = re.compile(
    r"""(?i)(?:(?:bearer|basic|token)[ \t]+)?(?P<value>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\S+)"""
)
_REST_OF_LINE = re.compile(r"(?P<value>[^\r\n]+)")
_BEARER = re.compile(r"(?i)\b(bearer[ \t]+)[A-Za-z0-9._~+/=-]+")


def mask_log_text(text: str, mask: str) -> str:
    """`text` (log lines, a command line) with `mask` in place of every value that follows a credential name -
    an assignment or a `--flag` - or the word "bearer". Names stay. A name is a credential when
    `is_sensitive_key` says so, or, in free text, when it ends in "key" (`Key=...`, `--key ...`). A cookie
    header loses the rest of its line; a numeric `...tokens` count stays."""
    parts: list[str] = []
    done = 0
    for found in _NAMED.finditer(text):
        name = found["name"].lower()
        if found.start() < done or not (is_sensitive_key(name) or name.endswith("key")):
            continue
        if not found["separator"].strip() and not name.startswith("--"):
            continue  # two words of a sentence
        value = (_REST_OF_LINE if name.endswith("cookie") else _VALUE).match(text, found.end())
        if value is None or (name.endswith("tokens") and value["value"].rstrip(",;)]}").isdigit()):
            continue
        parts += [text[done : value.start("value")], mask]
        done = value.end("value")
    parts.append(text[done:])
    return _BEARER.sub(lambda m: m.group(1) + mask, "".join(parts))
