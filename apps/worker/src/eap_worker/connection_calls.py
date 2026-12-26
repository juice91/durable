"""A call through a service connection (`http.request` with `connection`): which credential goes into the request,
and whether it may.

A connection's arguments hold its name only, so the tool resolves it here, right before it sends: the agent's own
list, the connection row, the run's grant, the service's rules (`eap_connections`), the address, and only then the
secrets. A refusal is `{error: {code, message}}` with a fixed message: never a host, a path or a value. Nothing is
sent after one."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote_plus, urlsplit

from sqlalchemy.engine import Engine

from eap_connections import (
    ConnectionConfigError,
    attach,
    check_conflict,
    credential_keys,
    request_url,
    resolve_target,
)
from eap_run_store.kb_sources import ConnectionStore
from eap_schemas.secrets import is_secret_ref
from eap_secrets import SecretsError
from eap_worker import guarded_call
from eap_worker.grants import denial_for_connection, record_denial

log = logging.getLogger("eap_worker.connection_calls")

_REFUSALS = {
    "connection_not_found": "there is no connection with this name",
    "connection_disabled": "the connection is disabled",
    "connection_not_granted": "this run may not use the connection",
    "secret_not_found": "a secret of the connection is missing",
    "secret_unreadable": "a secret of the connection cannot be read",
}


@dataclass(frozen=True)
class Prepared:
    """What a call through a connection sends: the URL (without the credential), and what the auth mode adds.
    `kept_hosts`: where a redirect may take the credential."""

    url: str
    # repr=False: these hold the credential.
    headers: dict[str, str] = field(repr=False)
    query: tuple[tuple[str, str], ...] = field(repr=False)
    kept_hosts: frozenset[str]


def connection_engine() -> Engine:
    """A seam for tests."""
    from eap_worker.runtime import get_runtime

    return get_runtime().engine


def _refused(code: str, message: str | None = None) -> dict[str, Any]:
    return guarded_call.refusal(code, message or _REFUSALS[code])


def _query_names(url: str) -> list[str]:
    """The parameter names in the URL's own query, decoded; `;` also separates, as some servers read it."""
    return [unquote_plus(part.split("=", 1)[0]) for part in re.split("[&;]", urlsplit(url).query) if part]


def prepare(
    deps: Any,
    *,
    connection: str,
    path: str | None,
    url: str | None,
    headers: Mapping[str, str] | None,
    query: Mapping[str, str] | None,
) -> Prepared | dict[str, Any]:
    """`Prepared`, or the refusal (blocking). `connection`, `path` and `url` may come from a model."""
    tenant_id = deps.tenant_id
    run_id = getattr(deps, "run_id", None)
    spec = getattr(deps, "spec", None)  # an agent run; a workflow step or a tool run has none
    if spec is not None and connection not in spec.connections:
        return _refused("connection_not_granted", "the agent does not list this connection")
    engine = connection_engine()
    store = ConnectionStore(engine)
    row = store.get_by_name(tenant_id, connection)
    if row is None:
        return _refused("connection_not_found")
    if not row.enabled:
        return _refused("connection_disabled")
    denial = denial_for_connection(tenant_id, run_id, row.id, row.name)
    if denial is not None:
        record_denial(tenant_id, run_id, denial)
        return _refused("connection_not_granted", denial.message)
    try:
        target = resolve_target(row.service, row.kind, row.base_url, row.config)
        full_url = request_url(target, path, url)
        # The address is accepted: only now is a secret read. No secret grant: the connection's covers its own.
        lookup = guarded_call.secret_lookup(engine, tenant_id)
        credentials: dict[str, str] = {}
        names: list[str] = []
        for key in credential_keys(row.kind):
            ref = row.credential_refs.get(key)
            if ref is None:
                continue  # `attach` decides whether the key may be absent
            name = is_secret_ref(ref)
            try:
                value = None if name is None else lookup(name)
            except SecretsError:
                log.warning("connection secret could not be read tenant=%s", tenant_id)
                return _refused("secret_unreadable")
            if value is None:
                return _refused("secret_not_found")
            credentials[key] = value
            names.append(name)
        attached = attach(target.auth, credentials, target.optional)
        check_conflict(attached, headers or {}, [*(query or {}), *_query_names(full_url)])
    except ConnectionConfigError as exc:
        return _refused(exc.code, str(exc))
    guarded_call.add_call_secrets(attached.mask, names)
    try:
        store.touch_used(tenant_id, row.id)
    except Exception as exc:  # noqa: BLE001 - a note for the list of connections, never the call's failure
        log.warning("connection last use not noted error_type=%s", type(exc).__name__)
    return Prepared(full_url, attached.headers, attached.query, target.allowed_hosts)


__all__ = ["Prepared", "connection_engine", "prepare"]
