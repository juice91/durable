"""Server-Sent Events for a run, per the run hand-off contract.

Frames, in order:
- `event: status` first (current display_status), again whenever it changes, and with every
  heartbeat (durability rule 6);
- durable events after the resume point as `event: run_event` with `id: <seq>`, read from
  `execution_events` (replay, then on each `LISTEN eap_run_events` wake-up of the run, with a
  fallback poll every `EAP_SSE_FALLBACK_POLL_S` seconds, default 5);
- live token deltas from `LISTEN eap_run_deltas`, filtered by run_id, as `event: delta` without an
  id (transient, durability rule 4);
- a `: heartbeat` comment every `heartbeat_interval`.

The stream ends right after it sends `run_completed` or `run_failed`, or when the run has a
terminal status and no further events (e.g. a client resuming after the final event).

Since AGUI.4 (D0) the engine is the format-agnostic item stream `eap_api.streams.native.run_items`
and these frames are its first formatter, `eap_api.streams.native_sse.NativeSseFormatter`; the
output is byte-identical to the engine that used to live here (pinned by a golden test).
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any, Protocol



from eap_api.streams.formatter import format_stream
# StreamSettings, DeltaSource and the terminal sets are re-exported: callers import them from here.
from eap_api.streams.native import (
    MAX_PENDING_DELTAS as _MAX_PENDING_DELTAS,
    TERMINAL_EVENT_TYPES,
    TERMINAL_STATUSES,
    DeltaSource,
    StreamSettings,
    WakeSource,
    no_wakeups,
    run_items,
)
from eap_api.streams.native_sse import NativeSseFormatter, event_json
from eap_observability import log_failure
from eap_schemas import RUN_EVENTS_CHANNEL, RunEvent

log = logging.getLogger("eap_api")

DELTA_CHANNEL = "eap_run_deltas"

def get_stream_settings() -> StreamSettings:
    fallback = float(os.environ.get("EAP_SSE_FALLBACK_POLL_S", "5"))
    if not fallback > 0:
        raise ValueError("EAP_SSE_FALLBACK_POLL_S must be a positive number of seconds")
    return StreamSettings(
        poll_interval=fallback, max_lifetime=float(os.environ.get("EAP_SSE_MAX_LIFETIME_S", "3600"))
    )


class PostgresDeltaSource:
    """One reconnecting LISTEN connection per process: it fans token deltas (`eap_run_deltas`) out
    to the subscribers of their run, and on a run-events notification (`eap_run_events`) sets the
    wake events of the run and its parent (`wakeups`). Notifications sent while it is not connected
    are lost, so each (re)connect wakes every subscriber; streams also poll slowly."""

    def __init__(self, conninfo: str) -> None:
        self.conninfo = conninfo
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._wakers: dict[str, set[asyncio.Event]] = {}
        self._listener_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def __call__(self, run_id: str) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_MAX_PENDING_DELTAS)
        async with self._lock:
            self._subscribers.setdefault(run_id, set()).add(queue)
            self._ensure_listener()
        try:
            yield self._iterate(queue)
        finally:
            async with self._lock:
                queues = self._subscribers.get(run_id)
                if queues is not None:
                    queues.discard(queue)
                    if not queues:
                        self._subscribers.pop(run_id, None)

    @asynccontextmanager
    async def wakeups(self, run_id: str) -> AsyncIterator[asyncio.Event]:
        """The WakeSource of eap_api.streams.native: an event set when `run_id` (or a child run of
        it) may have something new."""
        wake = asyncio.Event()
        async with self._lock:
            self._wakers.setdefault(run_id, set()).add(wake)
            self._ensure_listener()
        try:
            yield wake
        finally:
            async with self._lock:
                held = self._wakers.get(run_id)
                if held is not None:
                    held.discard(wake)
                    if not held:
                        self._wakers.pop(run_id, None)

    def _ensure_listener(self) -> None:
        if self._listener_task is None or self._listener_task.done():
            # A fresh, empty context: the listener outlives this request and serves every
            # tenant, so it must not inherit the request's tenant (log context) or trace.
            self._listener_task = asyncio.create_task(self._listen_forever(), context=contextvars.Context())

    async def _listen_forever(self) -> None:
        import psycopg

        while True:
            conn = None
            try:
                conn = await psycopg.AsyncConnection.connect(self.conninfo, autocommit=True)
                await conn.execute(f"LISTEN {DELTA_CHANNEL}")
                await conn.execute(f"LISTEN {RUN_EVENTS_CHANNEL}")
                # Whatever committed while nothing listened is read now.
                for held in tuple(self._wakers.values()):
                    for wake in held:
                        wake.set()
                async for notify in conn.notifies():
                    if notify.channel == RUN_EVENTS_CHANNEL:
                        self._wake(notify.payload)
                    else:
                        self._dispatch(notify.payload)
                raise ConnectionError("delta LISTEN connection closed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnecting listener must survive database outages
                # The error can quote the conninfo; only its type is logged.
                log_failure(log, "delta LISTEN connection ended; reconnecting", exc, code="delta_listen_failed")
                await asyncio.sleep(1.0)
            finally:
                if conn is not None:
                    with suppress(Exception):
                        await conn.close()

    def _wake(self, raw_payload: str) -> None:
        try:
            payload = json.loads(raw_payload)
        except ValueError:
            return
        if not isinstance(payload, dict):
            return
        for run_id in (payload.get("run_id"), payload.get("parent_run_id")):
            if isinstance(run_id, str):
                for wake in self._wakers.get(run_id, ()):
                    wake.set()

    def _dispatch(self, raw_payload: str) -> None:
        try:
            payload = json.loads(raw_payload)
        except ValueError:
            return
        if not isinstance(payload, dict) or not isinstance(payload.get("run_id"), str):
            return
        for queue in tuple(self._subscribers.get(payload["run_id"], ())):
            if not queue.full():
                queue.put_nowait(payload)

    @staticmethod
    async def _iterate(queue: asyncio.Queue[dict[str, Any]]) -> AsyncIterator[dict[str, Any]]:
        while True:
            yield await queue.get()

    @property
    def subscriber_count(self) -> int:
        return sum(len(held) for held in (*self._subscribers.values(), *self._wakers.values()))

    async def close(self) -> None:
        task, self._listener_task = self._listener_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task


class StreamLease:
    """One admitted stream slot; release is idempotent for disconnect-safe cleanup."""

    def __init__(self, limiter: "StreamLimiter", principal: str) -> None:
        self._limiter = limiter
        self._principal = principal
        self._released = False
        self.shared: SharedSlot | None = None  # the slot in the shared limiter, when there is one

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._limiter._release(self._principal)
            if self.shared is not None:
                self.shared.release()


class SharedSlot(Protocol):
    def release(self) -> None: ...


class SlotSource(Protocol):
    def acquire(self, key: str, max_global: int, max_per_key: int) -> SharedSlot | None: ...


class StreamLimiter:
    """Global and per-principal admission control for SSE streams and other calls in flight. The caps are counted
    in this process and, with `shared` (`eap_api.shared_limits`), across every API process."""

    def __init__(self, max_global: int, max_per_principal: int, shared: SlotSource | None = None) -> None:
        self.max_global = max_global
        self.max_per_principal = max_per_principal
        self._shared = shared
        self._active = 0
        self._by_principal: dict[str, int] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, shared: SlotSource | None = None) -> "StreamLimiter":
        return cls(
            max_global=int(os.environ.get("EAP_SSE_MAX_STREAMS_GLOBAL", "200")),
            max_per_principal=int(os.environ.get("EAP_SSE_MAX_STREAMS_PER_PRINCIPAL", "10")),
            shared=shared,
        )

    def acquire(self, principal: str) -> StreamLease | None:
        """A slot, or None when a cap is reached. Blocks on the database with `shared`: `acquire_async` on the
        event loop."""
        with self._lock:
            if self._active >= self.max_global:
                return None
            if self._by_principal.get(principal, 0) >= self.max_per_principal:
                return None
            self._active += 1
            self._by_principal[principal] = self._by_principal.get(principal, 0) + 1
        lease = StreamLease(self, principal)
        if self._shared is None:
            return lease
        lease.shared = self._shared.acquire(principal, self.max_global, self.max_per_principal)
        if lease.shared is None:
            lease.release()
            return None
        return lease

    async def acquire_async(self, principal: str) -> StreamLease | None:
        if self._shared is None:
            return self.acquire(principal)
        attempt = asyncio.ensure_future(asyncio.to_thread(self.acquire, principal))
        try:
            return await asyncio.shield(attempt)
        except asyncio.CancelledError:
            attempt.add_done_callback(_release_late)  # the thread goes on: give back what it gets
            raise

    def _release(self, principal: str) -> None:
        with self._lock:
            count = self._by_principal[principal] - 1
            self._active -= 1
            if count:
                self._by_principal[principal] = count
            else:
                self._by_principal.pop(principal)

    @property
    def active(self) -> int:
        """The slots this process holds."""
        with self._lock:
            return self._active


def _release_late(attempt: "asyncio.Future[StreamLease | None]") -> None:
    if attempt.cancelled() or attempt.exception() is not None:
        return
    lease = attempt.result()
    if lease is not None:
        lease.release()


async def release_stream_slot(stream: AsyncIterator[str], lease: StreamLease) -> AsyncIterator[str]:
    try:
        async for chunk in stream:
            yield chunk
    finally:
        lease.release()


@asynccontextmanager
async def no_deltas(run_id: str) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
    """Delta source for databases without LISTEN/NOTIFY: never yields."""

    async def never() -> AsyncIterator[dict[str, Any]]:
        await asyncio.Event().wait()
        yield {}  # pragma: no cover

    yield never()


async def run_event_stream(
    *,
    run_id: str,
    after_seq: int,
    load_events: Callable[[int], list[RunEvent]],
    load_run: Callable[[], dict[str, Any] | None],
    delta_source: DeltaSource,
    settings: StreamSettings,
    wake_source: WakeSource = no_wakeups,
) -> AsyncIterator[str]:
    """Yield SSE frames for one run. `load_events`/`load_run` are blocking and run in a thread."""
    items = run_items(
        run_id=run_id,
        after_seq=after_seq,
        load_events=load_events,
        load_run=load_run,
        delta_source=delta_source,
        settings=settings,
        wake_source=wake_source,
    )
    async for frame in format_stream(items, NativeSseFormatter()):
        yield frame


def __getattr__(name: str):
    # The providers live in eap_api.deps (the one module that reads app.state); importing them here
    # eagerly would be a cycle, since deps imports DeltaSource and StreamLimiter from this module.
    if name in ("get_delta_source", "get_stream_limiter", "get_wake_source"):
        from eap_api import deps

        return getattr(deps, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
