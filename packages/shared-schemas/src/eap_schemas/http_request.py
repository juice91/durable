"""Secret references in `http.request` arguments, and the words of its approval card. Pure: no I/O.

A reference is a string equal to ``secret:<name>`` anywhere in `headers`, `query`, `json` or `body`; a
header value may also CONTAIN one (``Bearer secret:<name>``). The names are all the approval card
shows (method, host, path and these names), never a value."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from eap_schemas.secrets import EMBEDDED_REF, SecretArguments

HTTP_REQUEST_TOOL_ID = "http.request"
# The same request to the hosts an operator listed in EAP_HTTP_UNSAFE_ALLOW_HOSTS only, over http or https.
HTTP_REQUEST_UNSAFE_TOOL_ID = "http.request_unsafe"
# Whatever reads an `http.request` step (its hosts, its secrets, whether it only reads) reads both.
HTTP_TOOL_IDS: tuple[str, ...] = (HTTP_REQUEST_TOOL_ID, HTTP_REQUEST_UNSAFE_TOOL_ID)

# The arguments of `http.request` whose references are resolved; a header value may also contain one.
HTTP_REQUEST_SECRET_ARGS = SecretArguments(only=("headers", "query", "json", "body"), embedded=("headers",))


def http_request_secret_names(args: Any) -> list[str]:
    """The secret names an `http.request` call's arguments refer to (sorted, each once)."""
    return HTTP_REQUEST_SECRET_ARGS.names(args)


def http_request_summary(args: dict[str, Any]) -> str:
    """The approval card's wording: method, host and path (no query, no credentials) and the secret names."""
    method = str(args.get("method") or "GET").upper()
    try:
        parts = urlsplit(str(args.get("url") or ""))
        host = parts.hostname or "?"
        if parts.port:
            host = f"{host}:{parts.port}"
        path = parts.path or "/"
    except ValueError:
        host, path = "?", ""
    source = args.get("body_from_url")
    if isinstance(source, dict):
        try:
            source_host = urlsplit(str(source.get("url") or "")).hostname or "?"
        except ValueError:
            source_host = "?"
        path += f" with a body from {source_host}"
    names = http_request_secret_names(args)
    used = f" using secret {', '.join(names)}" if len(names) == 1 else f" using secrets {', '.join(names)}"
    return f"{method} {host}{path}{used if names else ''}"


__all__ = [
    "EMBEDDED_REF", "HTTP_REQUEST_SECRET_ARGS", "HTTP_REQUEST_TOOL_ID", "HTTP_REQUEST_UNSAFE_TOOL_ID", "HTTP_TOOL_IDS",
    "http_request_secret_names", "http_request_summary",
]
