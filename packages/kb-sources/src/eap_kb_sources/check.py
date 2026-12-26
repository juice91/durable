"""Checking a connection: the one function the `POST /settings/connections/{id}/check` route and the
`settings.connection.check` tool share, and `probe`, the request that shows a connection works.

The connection's secret references are resolved INSIDE this call (through the tenant's secret store, one
value at a time, handed only to the adapter or to the probe). A provider with an adapter is checked by it; any
other by `probe` against the service's test request. Either runs under a bounded
timeout (EAP_KB_SOURCE_CHECK_TIMEOUT_SECONDS, default 10 s, clamped to 0.5-30 s) and the outcome is
persisted on the connection (`last_checked_at`, `last_status`, `last_error_code`). Nothing a provider or
a secret store says leaves this function except a stable code and, for a probe, the HTTP status: the answer is
`{ok, checked_at, error_code, status}` and anything an adapter reports that is not one of `ERROR_CODES` becomes
`connection_response_invalid`.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx2

from eap_connections import (
    STEP_MODES,
    ConnectionConfigError,
    Target,
    attach,
    check_conflict,
    credential_keys,
    request_url,
    resolve_target,
)
from eap_run_store.kb_sources import Connection, ConnectionStore
from eap_secrets.outbound import OutboundBlocked, OutboundPolicy
from eap_secrets.outbound_errors import walk_chain

from eap_kb_sources.adapter import ConnectionSnapshot, secret_name
from eap_kb_sources.errors import (
    CONNECTION_AUTH_FAILED,
    CONNECTION_DISABLED,
    CONNECTION_NOT_FOUND,
    CONNECTION_RESPONSE_INVALID,
    CONNECTION_UNREACHABLE,
    ERROR_CODES,
    SECRET_MISSING,
    SOURCE_ADAPTER_NOT_FOUND,
    SourceError,
)
from eap_kb_sources.registry import adapter_for_provider

log = logging.getLogger("eap_kb_sources.check")

TIMEOUT_ENV = "EAP_KB_SOURCE_CHECK_TIMEOUT_SECONDS"
DEFAULT_TIMEOUT_SECONDS = 10.0
MIN_TIMEOUT_SECONDS = 0.5
MAX_TIMEOUT_SECONDS = 30.0

# The codes a probe adds to the sync's own (`ERROR_CODES`).
CONNECTION_TEST_FAILED = "connection_test_failed"
CONNECTION_HOST_REFUSED = "connection_host_refused"

# While a probe runs, the HTTP libraries log nothing: at DEBUG they write response headers, which can repeat the
# credential that was sent.
_PROBING: ContextVar[bool] = ContextVar("eap_connection_probe", default=False)


def _outside_a_probe(record: logging.LogRecord) -> bool:
    return not _PROBING.get()


for _name in ("httpx2", "httpcore2.connection", "httpcore2.http11", "httpcore2.http2", "httpcore2.proxy"):
    logging.getLogger(_name).addFilter(_outside_a_probe)


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    status: int | None
    error_code: str | None


async def probe(
    target: Target, credentials: Mapping[str, str], policy: OutboundPolicy, timeout: float
) -> ProbeResult:
    """Send the target's test request (`GET /` without one) with `credentials` attached, to an allowed host only and
    through the outbound policy. No redirect is followed and the body of the answer is never read. Never raises for
    what a service, a network or a credential does; the result holds the status and a stable code only."""
    try:
        attached = attach(target.auth, credentials, target.optional)
        method, path = (target.test.method, target.test.path) if target.test else ("GET", "/")
        url = request_url(target, path, None)
        check_conflict(attached, (), (name for name, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)))
    except ConnectionConfigError as exc:
        return ProbeResult(False, None, SECRET_MISSING if exc.code == "secret_not_found" else exc.code)
    if attached.query:
        url += ("&" if "?" in url else "?") + urlencode(attached.query)
    status: int | None = None
    token = _PROBING.set(True)
    try:
        async with asyncio.timeout(timeout):
            async with policy.http_client(timeout=httpx2.Timeout(timeout)) as client:
                async with client.stream(method, url, headers=attached.headers) as response:
                    status = response.status_code
    except Exception as exc:  # noqa: BLE001 - the text of the error can quote the URL or a header
        if status is None:
            blocked = next((e for e in walk_chain(exc) if isinstance(e, OutboundBlocked)), None)
            refused = blocked is not None and blocked.code != "host_unresolvable"
            log.warning("connection probe failed (%s)", type(exc).__name__)
            return ProbeResult(False, None, CONNECTION_HOST_REFUSED if refused else CONNECTION_UNREACHABLE)
    finally:
        _PROBING.reset(token)
    if 200 <= status < 300:
        return ProbeResult(True, status, None)
    return ProbeResult(False, status, CONNECTION_AUTH_FAILED if status in (401, 403) else CONNECTION_TEST_FAILED)


class SecretReader(Protocol):
    def resolve(self, tenant_id: str, name: str) -> str | None: ...


def check_timeout_seconds() -> float:
    raw = os.environ.get(TIMEOUT_ENV)
    try:
        value = float(raw) if raw is not None and raw.strip() else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        value = DEFAULT_TIMEOUT_SECONDS
    if value != value:  # NaN
        value = DEFAULT_TIMEOUT_SECONDS
    return min(max(value, MIN_TIMEOUT_SECONDS), MAX_TIMEOUT_SECONDS)


def load_providers() -> None:
    """Import the provider packages, which register their adapters (idempotent)."""
    from eap_kb_sources import providers  # noqa: F401


class _Resolver:
    def __init__(self, tenant_id: str, secrets: SecretReader) -> None:
        self._tenant, self._secrets = tenant_id, secrets

    def resolve(self, ref: str) -> str:
        value = self._secrets.resolve(self._tenant, secret_name(ref))
        if value is None:
            raise SourceError(SECRET_MISSING, "a secret of the connection is not stored")
        return value


def _stable(code: str | None) -> str:
    return code if code in ERROR_CODES else CONNECTION_RESPONSE_INVALID


def _adapter(provider: Any) -> Any:
    """The provider's adapter, None when no adapter has that name."""
    if not isinstance(provider, str):
        return None
    load_providers()
    try:
        return adapter_for_provider(provider)
    except SourceError as exc:
        if exc.code == SOURCE_ADAPTER_NOT_FOUND:
            return None
        raise


async def _probe_row(
    connection: Connection, secrets: SecretReader, policy: OutboundPolicy, timeout: float
) -> ProbeResult:
    """`probe` for a stored connection: its target, and the values behind its references."""
    try:
        target = resolve_target(connection.service, connection.kind, connection.base_url, connection.config)
    except ConnectionConfigError as exc:
        return ProbeResult(False, None, exc.code)
    resolver = _Resolver(connection.tenant_id, secrets)
    credentials = {}
    for key in credential_keys(connection.kind):
        ref = connection.credential_refs.get(key)
        if ref:
            credentials[key] = await asyncio.to_thread(resolver.resolve, ref)
    return await probe(target, credentials, policy, timeout)


async def check_connection(
    engine: Any, tenant_id: str, connection_id: str, secrets: SecretReader, *, timeout: float | None = None,
    policy: OutboundPolicy | None = None,
) -> dict[str, Any]:
    """`{ok, checked_at, error_code, status}`; raises `SourceError(connection_not_found)` for a connection that is not
    the tenant's (nothing is persisted then). Every other failure is the answer, never an exception. `status` is the
    HTTP status of a probe, None where an adapter checked or nothing was sent."""
    store = ConnectionStore(engine)
    connection = await asyncio.to_thread(store.get, tenant_id, str(connection_id))
    if connection is None:
        raise SourceError(CONNECTION_NOT_FOUND, "connection not found")
    code: str | None = None
    status: int | None = None
    bound = timeout if timeout is not None else check_timeout_seconds()
    if not connection.enabled:
        code = CONNECTION_DISABLED
    else:
        provider = connection.config.get("provider")
        try:
            adapter = _adapter(provider)
            if adapter is None:
                if connection.kind not in STEP_MODES:  # nothing but its adapter can use such a connection
                    raise SourceError(SOURCE_ADAPTER_NOT_FOUND, "no adapter for this connection's provider")
                probed = await _probe_row(connection, secrets, policy or OutboundPolicy.from_env(), bound)
                code, status = probed.error_code, probed.status
            else:
                snapshot = ConnectionSnapshot(
                    tenant_id=tenant_id, connection_id=connection.id, name=connection.name, provider=provider,
                    config=connection.config, secret_refs=connection.credential_refs, base_url=connection.base_url,
                )
                result = await asyncio.wait_for(
                    adapter.check_connection(snapshot, _Resolver(tenant_id, secrets)), timeout=bound
                )
                code = None if result.ok else _stable(result.error_code)
        except SourceError as exc:
            code = exc.code
        except (asyncio.TimeoutError, TimeoutError, OSError) as exc:
            log.warning("connection check failed (%s): connection=%s tenant=%s", type(exc).__name__, connection.id, tenant_id)
            code = CONNECTION_UNREACHABLE
        except Exception as exc:  # noqa: BLE001 - the text of an unexpected error can quote a credential
            log.warning("connection check failed (%s): connection=%s tenant=%s", type(exc).__name__, connection.id, tenant_id)
            code = CONNECTION_RESPONSE_INVALID
    await asyncio.to_thread(store.record_check, tenant_id, connection.id, "ok" if code is None else "error", code)
    return {
        "ok": code is None, "checked_at": datetime.now(timezone.utc).isoformat(), "error_code": code, "status": status,
    }
