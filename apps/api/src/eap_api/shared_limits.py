"""Rate limits and concurrency caps that hold across API processes and replicas (`EAP_RATE_LIMIT_BACKEND=shared`).

The per-process limiters (`eap_api.sse.StreamLimiter`, `eap_api.inbound_guard.InboundGuard`,
`eap_api.otlp_limits.TokenBucketLimiter`) stay in front with the same settings and then ask here. So a flood is
refused in memory and one key costs the database at most its limit per process, and when the database cannot answer
what is left is the per-process limit (N processes: N times the setting), never no limit.

Per limiter, when the database cannot answer:

- rate buckets (webhook address and trigger, external address and key, Agent Cards, OTLP): **open** to the
  per-process limit. They guard against a runaway sender, and what they guard needs the database anyway.
- SSE stream slots and MCP control calls: **open** to the per-process cap. They protect the process's own capacity,
  which the per-process cap still does, and an operator needs the control endpoint most while something is broken.
- external callers' calls in flight: **closed** (refused, "retry shortly"). The caller is outside the platform, one
  call can hold a connection for minutes and start paid work, and refusing is a retry for it, nothing lost.

A concurrency slot is a lease that this process renews while it holds it. A process that dies stops renewing, and
its slots are free again when the lease expires (`LEASE_SECONDS`)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Protocol

from eap_observability.redaction import log_failure
from eap_run_store.limits import Lease

log = logging.getLogger("eap_api.limits")

BACKEND_ENV = "EAP_RATE_LIMIT_BACKEND"
BACKENDS = ("memory", "shared")
SALT_ENV = "EAP_AUDIT_HASH_SALT"
LEASE_SECONDS = 30.0  # how long a dead process keeps its slots
RENEW_EVERY_SECONDS = 10.0  # three heartbeats per lease
PRUNE_EVERY_SECONDS = 60.0
BUCKET_IDLE_SECONDS = 600.0  # far past the 60 s in which an idle bucket is full again
WAIT_SECONDS = 5.0  # above the store's own statement and pool timeouts


class LimitConfigError(RuntimeError):
    """The rate limit configuration refuses to start."""


def backend_from_env(env: Mapping[str, str] | None = None) -> str:
    """`memory` (the default: per process, for one API process) or `shared` (Postgres, across processes)."""
    env = os.environ if env is None else env
    value = env.get(BACKEND_ENV, "").strip().lower() or "memory"
    if value not in BACKENDS:
        raise LimitConfigError(f"{BACKEND_ENV} must be one of {', '.join(BACKENDS)}")
    return value


class BucketStore(Protocol):
    def take(self, scope: str, key_hash: str, per_minute: int) -> float | None: ...
    def prune(self, idle_seconds: float) -> int: ...


class LeaseStore(Protocol):
    def acquire(self, lease: Lease, *, max_global: int, max_per_key: int, ttl_seconds: float) -> bool: ...
    def renew(self, leases: list[Lease], *, ttl_seconds: float) -> None: ...
    def release(self, ids: list[uuid.UUID]) -> None: ...


def key_hash(key: str) -> str:
    """What is stored for a key (a client address, a tenant's principal): HMAC-SHA256 under the deployment's
    `EAP_AUDIT_HASH_SALT` when set, else SHA-256. Every process of a deployment must agree on it."""
    salt = os.environ.get(SALT_ENV, "")
    raw = key.encode("utf-8", "surrogatepass")
    if salt:
        return hmac.new(salt.encode(), raw, hashlib.sha256).hexdigest()
    return hashlib.sha256(raw).hexdigest()


class SharedRates:
    """One limiter's buckets in the database; fail open (the caller's own bucket has already said yes)."""

    def __init__(self, owner: "SharedLimits", scope: str) -> None:
        self._owner = owner
        self._scope = scope

    def acquire(self, key: str, per_minute: int) -> float | None:
        """None when the request may go ahead, else the seconds until a token is available."""
        try:
            retry = self._owner._rates.take(self._scope, key_hash(key), per_minute)
        except Exception as exc:  # noqa: BLE001 - fail open, see the module docstring
            log_failure(log, "the shared rate limit is unavailable; the per-process limit applies", exc,
                        code="rate_limit_store_unavailable")
            return None
        self._owner._prune_if_due()
        return retry


class SharedSlot:
    """One slot held in the database. `release` is idempotent."""

    def __init__(self, keeper: "LeaseKeeper | None", lease: Lease | None) -> None:
        self._keeper = keeper
        self._lease = lease

    def release(self) -> None:
        lease, self._lease = self._lease, None
        if lease is not None and self._keeper is not None:
            self._keeper.release(lease)


class SharedSlots:
    """One limiter's concurrency slots in the database."""

    def __init__(self, keeper: "LeaseKeeper", scope: str, fail_open: bool) -> None:
        self._keeper = keeper
        self._scope = scope
        self._fail_open = fail_open

    def acquire(self, key: str, max_global: int, max_per_key: int) -> SharedSlot | None:
        """A slot, or None when the caps are reached. When the database cannot answer: a slot that holds nothing
        (fail open) or None (fail closed). Blocking: not for the event loop."""
        lease = Lease(uuid.uuid4(), self._scope, key_hash(key))
        try:
            taken = self._keeper.acquire(lease, max_global, max_per_key)
        except Exception as exc:  # noqa: BLE001 - this limiter's fail policy, see the module docstring
            log_failure(
                log,
                "the shared concurrency cap is unavailable; "
                + ("the per-process cap applies" if self._fail_open else "the call is refused"),
                exc, code="concurrency_store_unavailable",
            )
            return SharedSlot(None, None) if self._fail_open else None
        return SharedSlot(self._keeper, lease) if taken else None


class LeaseKeeper:
    """This process's leases: takes them, renews them while held and deletes them on release.

    Renewals and releases run one at a time on one thread, so a renewal cannot put back a lease that was just
    released. A release from the event loop is handed to that thread; the next acquire waits for it first, so a
    process always sees its own releases."""

    def __init__(self, store: LeaseStore, lease_seconds: float, renew_every: float) -> None:
        self._store = store
        self._ttl = lease_seconds
        self._every = renew_every
        self._lock = threading.Lock()
        self._held: dict[uuid.UUID, Lease] = {}
        self._releasing: set[Future] = set()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="eap-leases")
        self._stop = threading.Event()
        self._heartbeat: threading.Thread | None = None

    def acquire(self, lease: Lease, max_global: int, max_per_key: int) -> bool:
        with self._lock:
            releasing = list(self._releasing)
        if releasing:
            wait(releasing, timeout=WAIT_SECONDS)
        if not self._store.acquire(lease, max_global=max_global, max_per_key=max_per_key, ttl_seconds=self._ttl):
            return False
        with self._lock:
            self._held[lease.id] = lease
            if self._heartbeat is None and not self._stop.is_set():
                self._heartbeat = threading.Thread(target=self._beat, name="eap-lease-heartbeat", daemon=True)
                self._heartbeat.start()
        return True

    def release(self, lease: Lease) -> None:
        with self._lock:
            if self._held.pop(lease.id, None) is None or self._stop.is_set():
                return
            done = self._worker.submit(self._delete, [lease.id])
            self._releasing.add(done)
        done.add_done_callback(self._released)
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # not on an event loop: the caller may block until the slot is free
            wait([done], timeout=WAIT_SECONDS)

    def _released(self, done: Future) -> None:
        with self._lock:
            self._releasing.discard(done)

    def _delete(self, ids: list[uuid.UUID]) -> None:
        try:
            self._store.release(ids)
        except Exception as exc:  # noqa: BLE001 - the lease is no longer renewed, so it expires by itself
            log_failure(log, "a concurrency slot could not be released; it expires with its lease", exc,
                        code="concurrency_release_failed")

    def _beat(self) -> None:
        while not self._stop.wait(self._every):
            with self._lock:
                if self._stop.is_set():
                    return
                renewal = self._worker.submit(self._renew)
            wait([renewal])

    def _renew(self) -> None:
        with self._lock:
            leases = list(self._held.values())
        try:
            self._store.renew(leases, ttl_seconds=self._ttl)
        except Exception as exc:  # noqa: BLE001 - the next beat tries again
            log_failure(log, "concurrency leases could not be renewed", exc, code="concurrency_renew_failed")

    def close(self) -> None:
        """Stop the heartbeat and give every held slot back."""
        with self._lock:
            if self._stop.is_set():
                return
            self._stop.set()
            ids = list(self._held)
            self._held.clear()
            if ids:
                self._worker.submit(self._delete, ids)
        if self._heartbeat is not None:
            self._heartbeat.join(WAIT_SECONDS)
        self._worker.shutdown(wait=True)


class SharedLimits:
    """What one API process holds of the shared limits. `close` releases its slots and its database connections."""

    def __init__(
        self, rates: BucketStore, leases: LeaseStore, *, close: Callable[[], None] = lambda: None,
        lease_seconds: float = LEASE_SECONDS, renew_every: float = RENEW_EVERY_SECONDS,
        prune_every: float = PRUNE_EVERY_SECONDS,
    ) -> None:
        self._rates = rates
        self._leases = LeaseKeeper(leases, lease_seconds, renew_every)
        self._close = close
        self._prune_every = prune_every
        self._pruned_at = time.monotonic() - prune_every
        self._prune_lock = threading.Lock()

    def rates(self, scope: str) -> SharedRates:
        return SharedRates(self, scope)

    def slots(self, scope: str, *, fail_open: bool = True) -> SharedSlots:
        return SharedSlots(self._leases, scope, fail_open)

    def _prune_if_due(self) -> None:
        with self._prune_lock:
            now = time.monotonic()
            if now - self._pruned_at < self._prune_every:
                return
            self._pruned_at = now
        try:
            self._rates.prune(BUCKET_IDLE_SECONDS)
        except Exception as exc:  # noqa: BLE001 - housekeeping only
            log_failure(log, "idle rate limit buckets could not be pruned", exc, code="rate_limit_prune_failed")

    def close(self) -> None:
        self._leases.close()
        self._close()


__all__ = [
    "LimitConfigError", "SharedLimits", "SharedRates", "SharedSlot", "SharedSlots", "backend_from_env", "key_hash",
]
