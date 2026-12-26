"""Where a connection may send its credential.

The HTTP client is not imported here, so the rule is to accept only URLs that no client can read in a second way: a
plain ASCII authority, no user info, no backslash, no whitespace, and no dot segment at any depth of percent encoding.
What is accepted is handed to the client unchanged.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from pydantic import ConfigDict, TypeAdapter, ValidationError

from eap_connections.definitions import ProbeRequest, ServiceDefinition, definitions
from eap_connections.modes import STEP_MODES, Auth, ConnectionConfigError, credential_keys

_DEFAULT_PORT = 443
# Explicit ASCII classes: \w, \d and IGNORECASE would also take look-alike letters and digits.
_AUTHORITY = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*)(?::([0-9]{1,5}))?")
_MAX_DECODES = 5
# The adapter does not take this from the union's models, and the error stays reachable as __context__.
_AUTH = TypeAdapter(Auth, config=ConfigDict(hide_input_in_errors=True))


@dataclass(frozen=True)
class Target:
    base_url: str
    allowed_hosts: frozenset[str]
    auth: Auth
    optional: frozenset[str]
    test: ProbeRequest | None


def _host_key(authority: str) -> str | None:
    """``host`` or, on another port than 443, ``host:port``, in one spelling; None when it is neither."""
    match = _AUTHORITY.fullmatch(authority)
    if match is None:
        return None
    host, port = match.group(1).lower(), int(match.group(2) or _DEFAULT_PORT)
    if not 0 < port <= 65535:
        return None
    if host.startswith("["):
        try:
            host = f"[{ipaddress.IPv6Address(host[1:-1]).compressed}]"
        except ValueError:
            return None
    return host if port == _DEFAULT_PORT else f"{host}:{port}"


def _plain(text: str) -> bool:
    """No backslash, whitespace or unprintable character: clients disagree about or drop each of them."""
    return text.isprintable() and "\\" not in text and not any(c.isspace() for c in text)


def _url_host(url: str) -> str | None:
    """The host key of a plain https URL, else None."""
    if not isinstance(url, str) or not _plain(url) or url[:8].lower() != "https://":
        return None
    return _host_key(re.split(r"[/?#]", url[8:], maxsplit=1)[0])


def _stays_below(path: str) -> bool:
    """No ``.`` or ``..`` segment, however often it is percent encoded (a server may decode more than once)."""
    for _ in range(_MAX_DECODES):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    else:
        return False
    # U+FFFD: bytes that are not UTF-8, such as the overlong spelling of a dot.
    if "\\" in path or "\ufffd" in path or not path.isprintable():
        return False
    # ";": some servers drop path parameters before they resolve "..".
    return not any(segment.split(";", 1)[0] in (".", "..") for segment in path.split("/"))


def _safe_path(path: str) -> bool:
    return (
        path.startswith("/")
        and not path.startswith("//")
        and _plain(path)
        and "#" not in path
        and _stays_below(path.split("?", 1)[0])
    )


def host_allowed(allowed_hosts: Iterable[str], url: str) -> bool:
    """Whether ``url`` is a plain https URL on one of ``allowed_hosts``."""
    host = _url_host(url)
    return host is not None and host in {_host_key(entry) for entry in allowed_hosts}


def request_url(target: Target, path: str | None, url: str | None) -> str:
    """The URL to send to: ``path`` below the base URL, or a full ``url`` on an allowed host."""
    if (path is None) == (url is None):
        raise ConnectionConfigError("connection_target_invalid")
    if path is not None:
        if not _safe_path(path):
            raise ConnectionConfigError("connection_target_invalid")
        url = target.base_url.rstrip("/") + path
    else:
        assert url is not None
        url_path = url[8:].split("?", 1)[0].partition("/")[2]
        if "#" in url or not _stays_below(url_path):
            raise ConnectionConfigError("connection_host_refused")
    if not host_allowed(target.allowed_hosts, url):
        raise ConnectionConfigError("connection_host_refused")
    return url


def _base(base_url: str) -> tuple[str, str]:
    """(base URL without a trailing slash, its host key)."""
    host = _url_host(base_url)
    if host is None or "?" in base_url or "#" in base_url:
        raise ConnectionConfigError("connection_target_invalid")
    path = base_url[8:].partition("/")[2]
    if not _stays_below(path):
        raise ConnectionConfigError("connection_target_invalid")
    return base_url.rstrip("/"), host


def _allowed(configured: Any, base_host: str, definition: ServiceDefinition | None, own_host: bool) -> frozenset[str]:
    # A definition's hosts are a ceiling a connection may narrow. A self-hosted instance replaces them with its own.
    ceiling = None
    if definition is not None:
        ceiling = {base_host} if own_host else {_host_key(entry) for entry in definition.allowed_hosts}
    if configured is None:
        return frozenset(ceiling or {base_host})
    if not isinstance(configured, list | tuple) or not configured:
        raise ConnectionConfigError("connection_target_invalid")
    keys = {_host_key(entry) if isinstance(entry, str) else None for entry in configured}
    if None in keys:
        raise ConnectionConfigError("connection_target_invalid")
    if ceiling is not None and not keys <= ceiling:
        raise ConnectionConfigError("connection_host_refused")
    return frozenset(keys)


def _auth(kind: str, extra: Any, definition: ServiceDefinition | None) -> Auth:
    if extra is not None and (not isinstance(extra, Mapping) or "mode" in extra):
        raise ConnectionConfigError("connection_target_invalid")
    fields = definition.auth.model_dump(by_alias=True) if definition else {"mode": kind}
    try:
        return _AUTH.validate_python({**fields, **(extra or {})})
    except ValidationError:
        raise ConnectionConfigError("connection_target_invalid") from None


def _probe(configured: Any, definition: ServiceDefinition | None) -> ProbeRequest | None:
    probe = definition.test if definition else None
    if configured is not None:
        try:
            probe = ProbeRequest.model_validate(configured)
        except ValidationError:
            raise ConnectionConfigError("connection_target_invalid") from None
    if probe is not None and not _safe_path(probe.path):
        raise ConnectionConfigError("connection_target_invalid")
    return probe


def resolve_target(service: str, kind: str, base_url: str | None, config: Mapping[str, Any]) -> Target:
    """A connection row and its service's definition (none for ``custom`` and source-only services) as one target."""
    if kind not in STEP_MODES:
        raise ConnectionConfigError("connection_mode_unsupported")
    definition = definitions().get(service)
    if definition is not None:
        if definition.auth.mode != kind or (base_url and not definition.own_base_url):
            raise ConnectionConfigError("connection_target_invalid")
    base, host = _base(base_url or (definition.base_url if definition else ""))
    own_host = definition is not None and host != _base(definition.base_url)[1]
    optional = frozenset(
        key
        for key in credential_keys(kind)
        if definition is not None and key in definition.fields and not definition.fields[key].required
    )
    return Target(
        base_url=base,
        allowed_hosts=_allowed(config.get("allowed_hosts"), host, definition, own_host),
        auth=_auth(kind, config.get("auth"), definition),
        optional=optional,
        test=_probe(config.get("test"), definition),
    )
