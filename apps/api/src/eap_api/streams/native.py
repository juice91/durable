"""The native item stream of one run: format-agnostic, typed items (D0).

`run_items` is the stream engine `GET /runs/{id}/stream` was built on, with the SSE encoding taken
out. It yields, in order:
- `Status` first (the run row), again whenever `display_status` changes, and right after every
  `Heartbeat` (durability rule 6);
- `DurableEvent` for each durable event after the resume point, read from `execution_events`
  (replay, then again on each wake-up of the run, and every `poll_interval` at the latest);
- `Delta` for each live token delta from `LISTEN eap_run_deltas` of this run (transient,
  durability rule 4; never stored, no seq);
- `Heartbeat` every `heartbeat_interval`;
- `RunSummary` just before the terminal event, only when the caller passed `load_summary`.

The stream ends on `run_completed` / `run_failed` only once the run row is terminal (those are
separate commits; the terminal frame is held until the status commit, and is not reordered past
any earlier durable event; after `terminal_status_grace` it is sent anyway, for a worker that
died between the two commits), when the run has a terminal status and no further events, when the
run disappears, or at `max_lifetime`.

Each output format is a `StreamFormatter` (eap_api.streams.formatter) that turns these items into
frames: the native SSE (eap_api.streams.native_sse) and AG-UI (eap_api.ag_ui). Nothing here knows
any output format.

**Wake-ups.** Postgres stays the source of truth: a wake-up (`LISTEN eap_run_events`, sent by every
event append and status write) only says "read now". Reads that wake-ups cause are at least
`wake_min_interval` apart, so a busy run tree coalesces its notifications. A notification can be
lost (the listener reconnecting, a writer of an older release), and `recovering` / `sleeping` change
with time alone, so the stream also reads every `poll_interval` (the fallback).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, Literal

from eap_observability import log_failure
from eap_schemas import RunEvent

log = logging.getLogger("eap_api")

TERMINAL_EVENT_TYPES = frozenset({"run_completed", "run_failed"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "needs_attention", "skipped"})
MAX_PENDING_DELTAS = 1000

# A delta source opens a subscription for one run: entering it must start listening (so nothing
# sent after replay begins is lost) and yields an async iterator of delta payload dicts.
DeltaSource = Callable[[str], AbstractAsyncContextManager[AsyncIterator[dict[str, Any]]]]


# A wake source opens a subscription for one run: entering it must start listening and yields an event
# that is set whenever the run, or a child run of it, may have something new. The reader clears it.
WakeSource = Callable[[str], AbstractAsyncContextManager[asyncio.Event]]


@asynccontextmanager
async def no_wakeups(run_id: str) -> AsyncIterator[asyncio.Event]:
    """A wake source that never wakes: the stream polls every `poll_interval`."""
    yield asyncio.Event()


class WakeMarker:
    """Puts itself into a stream's queue when the run's wake event is set, at most once until the
    reader takes it: a wake-up during a read leads to exactly one more read."""

    def __init__(self) -> None:
        self.queued = False

    async def pump(self, wake: asyncio.Event, queue: asyncio.Queue[Any]) -> None:
        while True:
            await wake.wait()
            wake.clear()
            if not self.queued:
                self.queued = True
                queue.put_nowait(self)

    def take(self, last_read: float, settings: StreamSettings, poll_at: float) -> float:
        """The next read time, after the reader took the marker from its queue."""
        self.queued = False
        return min(poll_at, last_read + settings.wake_min_interval)


@dataclass(frozen=True)
class StreamSettings:
    # The longest a stream goes without reading Postgres. With a wake source this is only the
    # fallback (the API sets it from EAP_SSE_FALLBACK_POLL_S).
    poll_interval: float = 0.5
    heartbeat_interval: float = 10.0
    max_lifetime: float = 3600.0
    # How long a terminal event may wait for the terminal run status before it is sent anyway
    # (a worker that died between the two commits). Normally the status follows within ms.
    terminal_status_grace: float = 30.0
    # The shortest time between two reads that wake-ups cause.
    wake_min_interval: float = 0.1


@dataclass(frozen=True)
class ChildScope:
    """Marks an item of a workflow agent step's child run (merged in by the workflow stream); the
    native `run_items` of one run never sets it."""

    step_id: str
    run_id: str


@dataclass(frozen=True)
class DurableEvent:
    """One durable event (`execution_events` row)."""

    event: RunEvent
    scope: ChildScope | None = None

    @property
    def seq(self) -> int:
        return self.event.seq

    @property
    def type(self) -> str:
        return self.event.type

    @property
    def data(self) -> dict[str, Any]:
        return self.event.data


@dataclass(frozen=True)
class Delta:
    """One live token delta. `payload` is the NOTIFY payload exactly as received."""

    payload: dict[str, Any]
    scope: ChildScope | None = None

    @property
    def model_request(self) -> int | None:
        value = self.payload.get("model_request")
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    @property
    def attempt(self) -> str | None:
        value = self.payload.get("attempt")
        return value if isinstance(value, str) else None

    @property
    def text(self) -> str:
        value = self.payload.get("delta")
        return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class Status:
    """The run row as read (`id`, `status`, `display_status`, ...)."""

    run: dict[str, Any]

    @property
    def display_status(self) -> str:
        return str(self.run.get("display_status"))


@dataclass(frozen=True)
class Heartbeat:
    """Keep-alive; a `Status` of the same run follows immediately."""


@dataclass(frozen=True)
class RunSummary:
    """What the caller's `load_summary` returned, read once just before the terminal event (e.g.
    the run's per-model usage for AG-UI's `RUN_FINISHED.usage`)."""

    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FeedbackItems:
    """The viewing principal's own message feedback on this run, read at replay time (never a
    durable event: feedback is per user, run events are shared by the tenant)."""

    rows: list[dict[str, Any]] = field(default_factory=list)


StreamItem = DurableEvent | Delta | Status | Heartbeat | RunSummary | FeedbackItems
EndReason = Literal["terminal", "expired", "gone"]


class ItemStream:
    """`run_items` as an object, so a formatter driver can learn why it ended (`end_reason`)."""

    def __init__(
        self,
        *,
        run_id: str,
        after_seq: int,
        load_events: Callable[[int], list[RunEvent]],
        load_run: Callable[[], dict[str, Any] | None],
        delta_source: DeltaSource,
        settings: StreamSettings,
        load_summary: Callable[[], dict[str, Any]] | None = None,
        load_feedback: Callable[[], list[dict[str, Any]]] | None = None,
        wake_source: WakeSource = no_wakeups,
    ) -> None:
        self.wake_source = wake_source
        self.run_id = run_id
        self.after_seq = after_seq
        self.load_events = load_events
        self.load_run = load_run
        self.delta_source = delta_source
        self.settings = settings
        self.load_summary = load_summary
        self.load_feedback = load_feedback
        self.end_reason: EndReason = "gone"

    async def _trailing_feedback(self) -> list[FeedbackItems]:
        """The viewer's own feedback rows (latest state per message), sent just before the terminal
        frame so no AG-UI event follows it."""
        if self.load_feedback is None:
            return []
        rows = await asyncio.to_thread(self.load_feedback)
        return [FeedbackItems(list(rows))] if rows else []

    async def __aiter__(self) -> AsyncIterator[StreamItem]:  # noqa: C901 - one loop, kept as in sse.py
        run_id = self.run_id
        settings = self.settings
        # Live deltas (bounded: dropped when full) and the one wake marker.
        queue: asyncio.Queue[Any] = asyncio.Queue()
        marker = WakeMarker()
        expires_at = time.monotonic() + settings.max_lifetime

        async def pump(deltas: AsyncIterator[dict[str, Any]]) -> None:
            try:
                async for delta in deltas:
                    if delta.get("run_id") == run_id and queue.qsize() < MAX_PENDING_DELTAS:
                        queue.put_nowait(delta)
            except Exception as exc:  # noqa: BLE001 - losing live deltas must not end the durable stream
                log_failure(log, "delta subscription ended", exc, code="delta_subscription_failed", run_id=run_id)

        async def summary() -> RunSummary | None:
            if self.load_summary is None:
                return None
            return RunSummary(dict(await asyncio.to_thread(self.load_summary)))

        # Both subscriptions start before the first read, so nothing committed after it is missed.
        async with self.wake_source(run_id) as wake, self.delta_source(run_id) as deltas:
            pump_task = asyncio.create_task(pump(deltas))
            wake_task = asyncio.create_task(marker.pump(wake, queue))
            try:
                run = await asyncio.to_thread(self.load_run)
                if run is None:
                    self.end_reason = "gone"
                    return
                yield Status(run)
                shown_status = run["display_status"]
                last_seq = self.after_seq
                pending_terminal: RunEvent | None = None
                pending_since = 0.0
                next_heartbeat = time.monotonic() + settings.heartbeat_interval

                while True:
                    if time.monotonic() >= expires_at:
                        self.end_reason = "expired"
                        return
                    last_read = time.monotonic()
                    if pending_terminal is None:
                        for event in await asyncio.to_thread(self.load_events, last_seq):
                            if time.monotonic() >= expires_at:
                                self.end_reason = "expired"
                                return
                            last_seq = event.seq
                            if event.type in TERMINAL_EVENT_TYPES:
                                # The end event and terminal run status are separate commits. Hold
                                # the public terminal frame until the status commit is visible, so
                                # a client whose stream has closed can immediately read a terminal
                                # run row. Store guards guarantee nothing after `end` is visible.
                                pending_terminal = event
                                pending_since = time.monotonic()
                                break
                            yield DurableEvent(event)
                    run = await asyncio.to_thread(self.load_run)
                    if run is None:
                        self.end_reason = "gone"
                        return
                    if run["display_status"] != shown_status:
                        shown_status = run["display_status"]
                        yield Status(run)
                    if pending_terminal is not None and (
                        run["status"] in TERMINAL_STATUSES
                        or time.monotonic() - pending_since >= settings.terminal_status_grace
                    ):
                        if (item := await summary()) is not None:
                            yield item
                        for trailing in await self._trailing_feedback():
                            yield trailing
                        yield DurableEvent(pending_terminal)
                        self.end_reason = "terminal"
                        return
                    if run["status"] in TERMINAL_STATUSES:
                        # The worker writes the end event before the terminal status, so one more
                        # read picks up anything written since the read above; then nothing more.
                        for event in await asyncio.to_thread(self.load_events, last_seq):
                            if time.monotonic() >= expires_at:
                                self.end_reason = "expired"
                                return
                            last_seq = event.seq
                            if event.type in TERMINAL_EVENT_TYPES:
                                if (item := await summary()) is not None:
                                    yield item
                                for trailing in await self._trailing_feedback():
                                    yield trailing
                                yield DurableEvent(event)
                                self.end_reason = "terminal"
                                return
                            yield DurableEvent(event)
                        self.end_reason = "terminal"
                        return

                    # Until a wake-up or the fallback poll: forward deltas as they arrive, heartbeat
                    # when due.
                    poll_at = time.monotonic() + settings.poll_interval
                    while (now := time.monotonic()) < poll_at:
                        if now >= expires_at:
                            self.end_reason = "expired"
                            return
                        if now >= next_heartbeat:
                            yield Heartbeat()
                            yield Status(run)
                            next_heartbeat = now + settings.heartbeat_interval
                        try:
                            delta = await asyncio.wait_for(
                                queue.get(), min(poll_at, next_heartbeat, expires_at) - now
                            )
                        except TimeoutError:
                            continue
                        if delta is marker:
                            poll_at = marker.take(last_read, settings, poll_at)
                            continue
                        # A held terminal event is the next durable frame. Live deltas that arrive
                        # while waiting for the status commit stay out of the stream, so they cannot
                        # land ahead of that event.
                        if pending_terminal is None:
                            yield Delta(delta)
            finally:
                for task in (pump_task, wake_task):
                    task.cancel()
                for task in (pump_task, wake_task):
                    with suppress(asyncio.CancelledError, Exception):
                        await task


def run_items(
    *,
    run_id: str,
    after_seq: int,
    load_events: Callable[[int], list[RunEvent]],
    load_run: Callable[[], dict[str, Any] | None],
    delta_source: DeltaSource,
    settings: StreamSettings,
    load_summary: Callable[[], dict[str, Any]] | None = None,
    load_feedback: Callable[[], list[dict[str, Any]]] | None = None,
    wake_source: WakeSource = no_wakeups,
) -> ItemStream:
    """The typed items of one run. `load_events` / `load_run` / `load_summary` are blocking and
    run in a thread. Iterate it with `async for`; afterwards `end_reason` says why it ended."""
    return ItemStream(
        run_id=run_id,
        after_seq=after_seq,
        load_events=load_events,
        load_run=load_run,
        delta_source=delta_source,
        settings=settings,
        load_summary=load_summary,
        load_feedback=load_feedback,
        wake_source=wake_source,
    )
