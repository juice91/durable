"""Opening an MCP server's sealed header values, for the worker and the API alike.

A header value is sealed as it was typed. Opening it decrypts it and replaces each reference to a stored tenant
secret: the whole value (`secret:<name>`) or a reference inside it (`Bearer secret:<name>`). (A managed
server's env values are separate: there a reference is the whole value.)"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from eap_run_store.secrets import SecretStore
from eap_schemas.secrets import secret_names, substitute_refs
from eap_secrets import Keyring, SecretsError, mcp_header_context


class HeaderSecretError(Exception):
    """A header's reference cannot be used. Carries the secret's name, never a value."""

    code: str

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(name)

    def __str__(self) -> str:
        return f"{self.code}: secret:{self.name}"


class HeaderSecretMissing(HeaderSecretError):
    code = "secret_not_found"


class HeaderSecretRefused(HeaderSecretError):
    code = "permission_denied"


@dataclass(frozen=True)
class OpenedHeaders:
    """The header values to send, and the stored secrets put into them (both to be redacted)."""

    headers: dict[str, str] = field(repr=False)
    secret_values: tuple[str, ...] = field(default=(), repr=False)


def open_headers(
    ring: Keyring,
    store: SecretStore,
    tenant_id: str,
    server_id: str,
    rows: Iterable[tuple[str, Any, str]],
    may_use: Callable[[str], bool] | None = None,
) -> OpenedHeaders:
    """The server's sealed `rows` (header name, ciphertext, key id) opened (blocking). `may_use(name)`, when
    given, is asked for every referenced name before any stored value is read.

    Raises HeaderSecretRefused or HeaderSecretMissing, or SecretsError (a value cannot be decrypted)."""
    sealed = {
        name: ring.decrypt(bytes(ciphertext), key_id, context=mcp_header_context(tenant_id, server_id, name))
        for name, ciphertext, key_id in rows
    }
    if may_use is not None:
        for name in secret_names(list(sealed.values()), embedded=True):
            if not may_use(name):
                raise HeaderSecretRefused(name)
    used: list[str] = []

    def value(name: str, _path: tuple[Any, ...]) -> str:
        found = store.resolve(tenant_id, name)
        if found is None:
            raise HeaderSecretMissing(name)
        used.append(found)
        return found

    return OpenedHeaders(substitute_refs(sealed, value, embedded=True), tuple(used))


def referenced_names(
    ring: Keyring | None, tenant_id: str, server_id: str, rows: Iterable[tuple[str, Any, str]]
) -> list[str] | None:
    """The secret names the server's sealed header `rows` refer to, without reading any stored secret; None when
    a header cannot be opened (no platform key, or not sealed with it), so the answer is unknown."""
    if ring is None:
        return None
    try:
        opened = [
            ring.decrypt(bytes(ciphertext), key_id, context=mcp_header_context(tenant_id, server_id, name))
            for name, ciphertext, key_id in rows
        ]
    except SecretsError:  # carries no key material or value
        return None
    return secret_names(opened, embedded=True)


__all__ = ["HeaderSecretError", "HeaderSecretMissing", "HeaderSecretRefused", "OpenedHeaders", "open_headers", "referenced_names"]
