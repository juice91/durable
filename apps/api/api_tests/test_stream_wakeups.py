"""Streams wake on `eap_run_events` notifications and read Postgres; a slow fallback poll covers a
lost notification.

Every wake test uses a fallback interval far longer than its deadline, so only the wake-up can pass
it; every fallback test sends no wake-up at all.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from eap_api import sse
from eap_api.streams.native import DurableEvent, Status, StreamSettings, run_items
from eap_api.streams.workflow import WorkflowItemStream
from eap_schemas import RUN_EVENTS_CHANNEL, RunEvent

RUN = "5b0e0a4e-8f00-4c51-a7a0-000000000001"
CHILD = "5b0e0a4e-8f00-4c51-a7a0-000000000002"
TS = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
NEVER = 600.0  # a fallback interval no test waits for
SLOW = StreamSettings(poll_interval=NEVER, heartbeat_interval=NEVER, wake_min_interval=0.01)
DEADLINE = 10.0


def ev(seq: int, type_: str, data: dict[str, Any] | None = None, run_id: str = RUN) -> RunEvent:
    return RunEvent(run_id=run_id, seq=seq, type=type_, data=data or {}, ts=TS)


class Log:
    """A run whose events and status the test changes while a stream reads it."""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []
        self.status = "running"
        self.reads = 0

    def load_events(self, after: int) -> list[RunEvent]:
        self.reads += 1
        return [e for e in self.events if e.seq > after]

    def load_run(self, run_id: str = RUN) -> dict[str, Any]:
        return {"id": run_id, "status": self.status, "display_status": self.status}

    def load_ordered(self, after: int | None) -> list[Any]:
        self.reads += 1
        rows = [SimpleNamespace(position=i, event=e) for i, e in enumerate(self.events)]
        return [r for r in rows if after is None or r.position > after]


class Wakes:
    """A wake source the test rings by hand."""

    def __init__(self) -> None:
        self.subscribers: dict[str, list[asyncio.Event]] = {}

    @asynccontextmanager
    async def __call__(self, run_id: str) -> AsyncIterator[asyncio.Event]:
        event = asyncio.Event()
        self.subscribers.setdefault(run_id, []).append(event)
        try:
            yield event
        finally:
            self.subscribers[run_id].remove(event)

    def ring(self, run_id: str = RUN) -> None:
        for event in self.subscribers.get(run_id, []):
            event.set()


def _agent(log: Log, wakes: Wakes | None, settings: StreamSettings, after_seq: int = -1):
    kwargs: dict[str, Any] = {} if wakes is None else {"wake_source": wakes}
    return run_items(
        run_id=RUN, after_seq=after_seq, load_events=log.load_events, load_run=log.load_run,
        delta_source=sse.no_deltas, settings=settings, **kwargs,
    )


def _workflow(log: Log, wakes: Wakes | None, settings: StreamSettings, after: int | None = None):
    kwargs: dict[str, Any] = {} if wakes is None else {"wake_source": wakes}
    return WorkflowItemStream(
        run_id=RUN, after=after, load_ordered=log.load_ordered, load_run=log.load_run,
        delta_source=sse.no_deltas, settings=settings, **kwargs,
    )


async def _next(stream: AsyncIterator[Any], kind: type) -> Any:
    async with asyncio.timeout(DEADLINE):
        while True:
            item = await anext(stream)
            if isinstance(item, kind):
                return item


async def _started(items: Any) -> tuple[AsyncIterator[Any], asyncio.Task[Any]]:
    """The stream after its first (empty) read, with the next durable event pending."""
    stream = items.__aiter__()
    await _next(stream, Status)
    pending = asyncio.create_task(_next(stream, DurableEvent))
    await asyncio.sleep(0.05)
    assert not pending.done()
    return stream, pending


STREAMS = pytest.mark.parametrize("make", [_agent, _workflow], ids=["agent", "workflow"])


@STREAMS
def test_a_wake_up_delivers_a_new_event_before_the_fallback_poll(make):
    log, wakes = Log(), Wakes()

    async def scenario():
        items = make(log, wakes, SLOW)
        stream, pending = await _started(items)
        log.events.append(ev(0, "run_started"))
        wakes.ring()
        assert (await pending).type == "run_started"

        log.events.append(ev(1, "run_completed"))
        log.status = "completed"
        wakes.ring()
        assert (await _next(stream, DurableEvent)).type == "run_completed"
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), DEADLINE)
        assert items.end_reason == "terminal"
        assert wakes.subscribers[RUN] == []

    asyncio.run(scenario())


def test_the_held_terminal_event_is_sent_on_the_status_wake_up():
    log, wakes = Log(), Wakes()

    async def scenario():
        _, pending = await _started(_agent(log, wakes, SLOW))
        log.events.append(ev(0, "run_completed"))  # the `end` commit; the status is not written yet
        wakes.ring()
        await asyncio.sleep(0.1)
        assert not pending.done()
        log.status = "completed"  # the status commit notifies too
        wakes.ring()
        assert (await pending).type == "run_completed"

    asyncio.run(scenario())


@STREAMS
def test_the_fallback_poll_recovers_a_lost_notification(make):
    log, wakes = Log(), Wakes()

    async def scenario():
        _, pending = await _started(make(log, wakes, StreamSettings(poll_interval=0.2, heartbeat_interval=NEVER)))
        log.events.append(ev(0, "run_started"))  # no wake-up
        assert (await pending).type == "run_started"

    asyncio.run(scenario())


@STREAMS
def test_resume_after_a_position_reads_only_what_follows(make):
    log, wakes = Log(), Wakes()
    log.events = [ev(0, "run_started"), ev(1, "model_message"), ev(2, "run_completed")]
    log.status = "completed"

    async def scenario():
        return [i.seq async for i in make(log, wakes, SLOW, 0) if isinstance(i, DurableEvent)]

    assert asyncio.run(asyncio.wait_for(scenario(), DEADLINE)) == [1, 2]


@STREAMS
def test_a_burst_of_wake_ups_is_read_at_most_once_per_minimum_interval(make):
    log, wakes = Log(), Wakes()
    settings = StreamSettings(poll_interval=NEVER, heartbeat_interval=NEVER, wake_min_interval=0.2)

    async def scenario():
        _, pending = await _started(make(log, wakes, settings))
        before, began = log.reads, time.monotonic()
        while time.monotonic() - began < 0.5:
            wakes.ring()
            await asyncio.sleep(0.005)
        reads, elapsed = log.reads - before, time.monotonic() - began
        assert 1 <= reads <= int(elapsed / 0.2) + 2
        log.events.append(ev(0, "run_started"))
        wakes.ring()
        await pending

    asyncio.run(scenario())


@STREAMS
def test_an_idle_stream_reads_nothing_between_fallback_polls(make):
    log, wakes = Log(), Wakes()

    async def scenario():
        settings = StreamSettings(poll_interval=NEVER, heartbeat_interval=0.02)
        _, pending = await _started(make(log, wakes, settings))
        reads = log.reads
        await asyncio.sleep(0.2)  # many heartbeats
        assert log.reads == reads
        pending.cancel()

    asyncio.run(scenario())


@STREAMS
def test_the_maximum_lifetime_does_not_wait_for_the_fallback_poll(make):
    settings = StreamSettings(poll_interval=NEVER, heartbeat_interval=NEVER, max_lifetime=0.2)

    async def scenario():
        items = make(Log(), Wakes(), settings)
        async with asyncio.timeout(DEADLINE):
            async for _ in items:
                pass
        assert items.end_reason == "expired"

    asyncio.run(scenario())


def test_a_child_runs_wake_up_of_the_root_delivers_its_event():
    log, wakes = Log(), Wakes()
    log.events = [ev(0, "step_started", {"step_id": "ask", "step_type": "agent", "child_run_id": CHILD})]

    async def scenario():
        stream = _workflow(log, wakes, SLOW).__aiter__()
        await _next(stream, DurableEvent)
        pending = asyncio.create_task(_next(stream, DurableEvent))
        await asyncio.sleep(0.05)
        log.events.append(ev(0, "run_started", run_id=CHILD))
        wakes.ring(RUN)  # the source rings a child's parent
        item = await pending
        assert (item.scope.step_id, item.type) == ("ask", "run_started")

    asyncio.run(scenario())


def test_the_previous_turn_wait_ends_on_the_busy_runs_wake_up(monkeypatch):
    from eap_api.routes import ag_ui

    log, wakes = Log(), Wakes()
    monkeypatch.setattr(ag_ui, "_record", lambda c, new: SimpleNamespace(static_frames=["next turn"]))
    deps = ag_ui._StreamDeps(
        c=SimpleNamespace(tenant_id="t", svc=SimpleNamespace(get_run=lambda tenant, rid: log.load_run(str(rid)))),
        thread_id="thread", settings=SLOW, delta_source=sse.no_deltas, wake_source=wakes,
        agui=SimpleNamespace(previous_turn_wait_s=NEVER),
    )
    wait = SimpleNamespace(new_turn=SimpleNamespace(), busy_run_id=RUN, continuation=True)

    async def scenario():
        stream = ag_ui._wait_then_stream(deps, wait)
        assert "waiting" in await anext(stream)
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.05)
        assert not pending.done()
        log.status = "completed"
        wakes.ring()
        assert await asyncio.wait_for(pending, DEADLINE) == "next turn"
        assert wakes.subscribers[RUN] == []

    asyncio.run(scenario())


# --------------------------------------------------------------------------- the LISTEN connection


class Notify:
    def __init__(self, payload: Any, channel: str = RUN_EVENTS_CHANNEL) -> None:
        self.channel = channel
        self.payload = payload if isinstance(payload, str) else json.dumps(payload)


class FakeConnection:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()
        self.statements: list[str] = []

    async def execute(self, statement: str) -> None:
        self.statements.append(statement)

    async def notifies(self):
        while True:
            item = await self.queue.get()
            if item is None:
                return  # the server closed the connection
            yield item

    async def close(self) -> None:
        pass


@pytest.fixture
def connections(monkeypatch) -> list[FakeConnection]:
    made: list[FakeConnection] = []

    class AsyncConnection:
        @staticmethod
        async def connect(conninfo, autocommit):
            made.append(FakeConnection())
            return made[-1]

    monkeypatch.setitem(sys.modules, "psycopg", type("Psycopg", (), {"AsyncConnection": AsyncConnection}))
    return made


async def _rung(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), DEADLINE)
    event.clear()


def test_one_connection_wakes_the_run_and_its_parent_only(connections):
    async def scenario():
        source = sse.PostgresDeltaSource("postgresql://unused")
        async with source.wakeups("root") as root, source.wakeups("child") as child, source.wakeups("other") as other:
            async with source("child"):
                for event in (root, child, other):
                    await _rung(event)  # once LISTEN is established, everyone reads once
                assert len(connections) == 1
                assert connections[0].statements == ["LISTEN eap_run_deltas", "LISTEN eap_run_events"]

                for bad in ("not json", "[1]", {"run_id": 7}):
                    await connections[0].queue.put(Notify(bad))
                await connections[0].queue.put(
                    Notify({"tenant_id": "t", "run_id": "child", "parent_run_id": "root", "seq": 3})
                )
                await _rung(root)
                await _rung(child)
                assert not other.is_set()
                assert source.subscriber_count == 4
        assert source.subscriber_count == 0
        await source.close()

    asyncio.run(scenario())


def test_a_reconnect_wakes_every_subscriber_to_catch_up(connections, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(sse.asyncio, "sleep", lambda s: real_sleep(0))

    async def scenario():
        source = sse.PostgresDeltaSource("postgresql://unused")
        async with source.wakeups("run") as wake:
            await _rung(wake)
            await connections[0].queue.put(None)
            await _rung(wake)  # whatever was committed during the gap is read now
            assert len(connections) == 2
        await source.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------- settings


def test_the_fallback_interval_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv("EAP_SSE_FALLBACK_POLL_S", raising=False)
    assert sse.get_stream_settings().poll_interval == 5.0
    monkeypatch.setenv("EAP_SSE_FALLBACK_POLL_S", "8")
    assert sse.get_stream_settings().poll_interval == 8.0
    monkeypatch.setenv("EAP_SSE_FALLBACK_POLL_S", "0")
    with pytest.raises(ValueError, match="EAP_SSE_FALLBACK_POLL_S"):
        sse.get_stream_settings()


# --------------------------------------------------------------------------- against Postgres


@pytest.fixture
def database():
    """(engine, tenant) on the session's migrated schema."""
    import os

    from sqlalchemy import create_engine, text

    url = os.environ.get("EAP_TEST_DATABASE_URL")
    if not url:
        pytest.skip("eap_db: no migrated test schema")
    engine = create_engine(url)
    tenant = f"test_tenant_{uuid.uuid4().hex[:8]}"
    try:
        yield engine, tenant
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM execution_events WHERE tenant_id = :t"), {"t": tenant})
            conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"), {"t": tenant})
            conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant})
        engine.dispose()


def _conninfo(engine) -> str:
    return engine.url.set(drivername="postgresql").render_as_string(hide_password=False)


def test_a_committed_append_reaches_a_native_stream_and_resume_is_unchanged(database):
    from eap_run_store import EventLog, RunStore

    engine, tenant = database
    runs, log = RunStore(engine), EventLog(engine)
    run = uuid.uuid4()
    runs.create_run(tenant, uuid.uuid4(), 1, "hi", run)
    runs.mark_running(tenant, run)

    def stream(source, after_seq: int) -> AsyncIterator[str]:
        return sse.run_event_stream(
            run_id=str(run), after_seq=after_seq,
            load_events=lambda after: log.list_events(tenant, run, after_seq=after),
            load_run=lambda: runs.get_run(tenant, run),
            delta_source=source, wake_source=source.wakeups, settings=SLOW,
        )

    async def frame(frames: AsyncIterator[str], seq: int) -> None:
        async with asyncio.timeout(DEADLINE):
            while not (await anext(frames)).startswith(f"id: {seq}\n"):
                pass

    async def scenario():
        source = sse.PostgresDeltaSource(_conninfo(engine))
        try:
            frames = stream(source, -1)
            await anext(frames)  # the first status: subscribed
            pending = asyncio.create_task(frame(frames, 0))
            await asyncio.sleep(0.5)  # past the connect-time catch-up read: only NOTIFY can deliver
            await asyncio.to_thread(log.append, tenant, run, "start", "run_started", {})
            await pending
            await asyncio.to_thread(log.append, tenant, run, "model:0:final", "model_message", {"text": "yo"})
            await frame(frames, 1)
            await asyncio.to_thread(log.append, tenant, run, "end", "run_completed", {"output": "yo"})
            await asyncio.sleep(0.1)
            await asyncio.to_thread(runs.set_status, tenant, run, "completed", "yo")  # a separate commit
            await frame(frames, 2)
            assert [f async for f in frames] == []

            resumed = [f async for f in stream(source, 0)]  # Last-Event-ID: 0
            assert [f.split("\n")[0] for f in resumed if f.startswith("id: ")] == ["id: 1", "id: 2"]
        finally:
            await source.close()

    asyncio.run(scenario())


def test_a_committed_child_append_reaches_the_workflow_stream(database):
    from eap_run_store import EventLog, RunStore

    engine, tenant = database
    runs, log = RunStore(engine), EventLog(engine)
    root, child = uuid.uuid4(), uuid.uuid4()
    runs.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", root)
    runs.create_child_agent_run(tenant, uuid.uuid4(), 1, "hi", child, root, "ask")
    log.append(tenant, root, "step:ask:started", "step_started",
               {"step_id": "ask", "step_type": "agent", "child_run_id": str(child)})

    async def scenario():
        source = sse.PostgresDeltaSource(_conninfo(engine))
        try:
            items = WorkflowItemStream(
                run_id=str(root), after=None,
                load_ordered=lambda after: log.list_root_events(tenant, root, after),
                load_run=lambda rid: runs.get_run(tenant, uuid.UUID(rid)),
                delta_source=source, wake_source=source.wakeups, settings=SLOW,
            )
            stream = items.__aiter__()
            await _next(stream, DurableEvent)
            pending = asyncio.create_task(_next(stream, DurableEvent))
            await asyncio.sleep(0.5)
            await asyncio.to_thread(log.append, tenant, child, "start", "run_started", {})
            assert (await pending).scope.run_id == str(child)
            await stream.aclose()
        finally:
            await source.close()

    asyncio.run(scenario())
