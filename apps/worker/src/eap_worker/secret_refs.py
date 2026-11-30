"""The tenant's stored secrets, as the worker reads them.

An agent never holds a credential, only the reference `secret:<name>` (`eap_schemas.secrets`). Tool calls
resolve references through the one guarded path (eap_worker.guarded_call); an MCP server's own header and env
values are opened by eap_worker.mcp. Values are read through `eap_run_store.secrets.SecretStore`,
tenant-scoped.

An unknown reference is `SecretRefNotFound`, which names the reference (a name, not a value)."""

from __future__ import annotations

from typing import Any

from eap_schemas.secrets import is_secret_ref
from eap_secrets import load_keyring

SECRET_NOT_FOUND = "secret_not_found"


class SecretRefNotFound(Exception):
    """A `secret:<name>` reference with no stored value for the tenant. Carries the reference only."""

    def __init__(self, ref: str):
        self.ref = ref
        super().__init__(ref)  # pickle-safe (DBOS pickles step errors)

    def __str__(self) -> str:
        return f"{SECRET_NOT_FOUND}: {self.ref}"


def secret_store(engine: Any) -> Any:
    """A SecretStore on `engine` with the platform keyring (SecretsError when the key is unset)."""
    from eap_run_store.secrets import SecretStore

    return SecretStore(engine, load_keyring())


def resolve_string(value: str, tenant_id: str, store: Any) -> str:
    """One env value: the stored secret when the whole value is a reference, else unchanged (blocking)."""
    name = is_secret_ref(value)
    if name is None:
        return value
    resolved = store.resolve(tenant_id, name)
    if resolved is None:
        raise SecretRefNotFound(value)
    return resolved
