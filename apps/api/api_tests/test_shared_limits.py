"""Limits that hold across API processes: two limiter instances on connections of their own share one limit
(`EAP_RATE_LIMIT_BACKEND=shared`)."""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text

from eap_api.app import create_app
from eap_api.inbound_guard import InboundGuard
from eap_api.otlp_limits import TokenBucketLimiter
from eap_api.shared_limits import LimitConfigError, SharedLimits, backend_from_env
from eap_api.sse import StreamLimiter
from eap_run_store.limits import ConcurrencyLeaseStore, RateBucketStore, limiter_engine

from .run_helpers import PG_URL

requires_pg = pytest.mark.skipif(not (PG_URL or "").startswith("postgresql"), reason="needs Postgres")
UNREACHABLE = "postgresql+psycopg://nobody:nothing@127.0.0.1:1/none"


def process(url: str = PG_URL, **kwargs) -> SharedLimits:
    """What one API process holds: its own engine, stores and lease heartbeat."""
    engine = limiter_engine(url)
    return SharedLimits(RateBucketStore(engine), ConcurrencyLeaseStore(engine), close=engine.dispose, **kwargs)


@pytest.fixture
def processes():
    made = [process(), process()]
    yield made
    for one in made:
        one.close()


@pytest.fixture
def sql():
    engine = create_engine(PG_URL)

    def run(statement: str, **params):
        with engine.begin() as conn:
            result = conn.execute(text(statement), params)
            return result.all() if result.returns_rows else []

    yield run
    engine.dispose()


def name() -> str:
    return f"test-{uuid.uuid4().hex}"


def streams(owner: SharedLimits, scope: str, max_global: int, max_per_principal: int, **kwargs) -> StreamLimiter:
    return StreamLimiter(max_global, max_per_principal, shared=owner.slots(scope, **kwargs))


def until(condition, seconds: float = 15.0) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "the condition did not hold in time"
        time.sleep(0.02)


# --- configuration ---------------------------------------------------------------------------------------------


def test_the_backend_is_per_process_unless_shared_is_asked_for():
    assert backend_from_env({}) == "memory"
    assert backend_from_env({"EAP_RATE_LIMIT_BACKEND": " Shared "}) == "shared"
    assert backend_from_env({"EAP_RATE_LIMIT_BACKEND": "memory"}) == "memory"
    with pytest.raises(LimitConfigError):
        backend_from_env({"EAP_RATE_LIMIT_BACKEND": "redis"})


# --- rate limits -----------------------------------------------------------------------------------------------


@requires_pg
def test_two_processes_share_the_webhook_address_trigger_key_and_card_limits(processes):
    scope = name()
    a, b = (InboundGuard(4, shared=p.rates(scope)) for p in processes)
    for take in (
        lambda g: g.acquire_ip("203.0.113.7"),
        lambda g: g.acquire_trigger("trigger-1", 4),
        lambda g: g.acquire_key("tenant:key", 4),
        lambda g: g.acquire_card_ip("203.0.113.7", 4),
    ):
        assert [take(g) for g in (a, b, a, b)] == [None] * 4
        refused = take(a), take(b)
        assert all(wait is not None and wait > 0 for wait in refused)
    assert a.acquire_ip("203.0.113.8") is None  # per key


@requires_pg
def test_the_webhook_and_external_guards_keep_separate_buckets(processes):
    a, b = (InboundGuard(1, shared=processes[0].rates(scope)) for scope in (name(), name()))
    assert a.acquire_ip("203.0.113.7") is None and b.acquire_ip("203.0.113.7") is None


@requires_pg
def test_two_processes_share_the_otlp_limit(processes):
    scope = name()
    a, b = (TokenBucketLimiter(3, shared=p.rates(scope)) for p in processes)
    assert [a.acquire("key"), b.acquire("key"), a.acquire("key")] == [None] * 3
    assert b.acquire("key") is not None and a.acquire("key") is not None
    assert b.acquire("other") is None


@requires_pg
def test_a_limit_of_zero_writes_nothing(processes, sql):
    scope = name()
    assert TokenBucketLimiter(0, shared=processes[0].rates(scope)).acquire("key") is None
    assert InboundGuard(0, shared=processes[0].rates(scope)).acquire_ip("203.0.113.7") is None
    assert sql("SELECT count(*) FROM rate_limit_buckets WHERE scope = :s", s=scope)[0][0] == 0


@requires_pg
def test_a_flood_is_refused_in_the_process_without_writing_per_request(processes):
    """The local bucket stays in front: past the limit a sender costs the database nothing."""
    scope = name()
    store = processes[0]._rates
    calls: list[str] = []
    real = store.take
    store.take = lambda *args: (calls.append(args[1]), real(*args))[1]
    guard = InboundGuard(3, shared=processes[0].rates(scope))
    assert sum(guard.acquire_ip("203.0.113.7") is None for _ in range(50)) == 3
    assert len(calls) == 3


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _guard(method: str, *extra):
    def make(limit: int, clock: Clock, rates):
        guard = InboundGuard(limit, clock=clock, shared=rates)
        return lambda: getattr(guard, method)("sender", *(limit for _ in extra))

    return make


@requires_pg
@pytest.mark.parametrize(
    "make",
    [
        _guard("acquire_ip"),
        _guard("acquire_trigger", "limit"),
        _guard("acquire_key", "limit"),
        _guard("acquire_card_ip", "limit"),
        lambda limit, clock, rates: (
            lambda one=TokenBucketLimiter(limit, clock=clock, shared=rates): one.acquire("sender")
        ),
    ],
    ids=["webhook-or-external-address", "webhook-trigger", "external-key", "agent-card", "otlp"],
)
def test_a_minute_of_flood_on_one_process_costs_at_most_the_burst_and_the_refill_in_queries(processes, make):
    """Every shared rate limit, counted in SQL: 1,300 requests in one minute of one sender against a limit of 10
    reach the database at most 10 (the burst) + 10 (the minute's refill) times."""
    limit = 10
    owner, clock = processes[0], Clock()
    queries: list[str] = []

    def record(conn, cursor, statement, *args) -> None:  # noqa: ANN001
        if "INSERT INTO rate_limit_buckets" in statement:
            queries.append(statement)

    event.listen(owner._rates.engine, "before_cursor_execute", record)
    take = make(limit, clock, owner.rates(name()))
    admitted = sum(take() is None for _ in range(100))
    assert len(queries) == limit  # the burst; the other 90 were refused in memory
    for _ in range(60):
        clock.now += 1.0
        admitted += sum(take() is None for _ in range(20))
    assert limit < len(queries) <= 2 * limit
    # The shared bucket still decides: it refills with the database's clock, which this test's minute does not move
    # by more than a few tokens, so it admits fewer than the local bucket let through.
    assert limit <= admitted <= len(queries)


@requires_pg
def test_no_client_address_or_principal_is_stored(processes, sql):
    scope = name()
    InboundGuard(3, shared=processes[0].rates(scope)).acquire_ip("203.0.113.7")
    streams(processes[0], scope, 5, 5).acquire("tenant-x:alice@example.test")
    stored = [r[0] for r in sql("SELECT key_hash FROM rate_limit_buckets WHERE scope = :s", s=scope)]
    stored += [r[0] for r in sql("SELECT key_hash FROM concurrency_leases WHERE scope = :s", s=scope)]
    assert len(stored) == 2
    assert not any("203.0.113.7" in value or "alice" in value or "tenant-x" in value for value in stored)


@requires_pg
def test_idle_buckets_are_pruned_by_a_later_check(sql):
    owner = process(prune_every=0.0)
    try:
        old, scope = name(), name()
        owner.rates(old).acquire("k", 5)
        sql("UPDATE rate_limit_buckets SET updated_at = updated_at - interval '1 hour' WHERE scope = :s", s=old)
        owner.rates(scope).acquire("k", 5)
        assert sql("SELECT count(*) FROM rate_limit_buckets WHERE scope = :s", s=old)[0][0] == 0
    finally:
        owner.close()


def test_rates_fail_open_to_the_per_process_limit_when_the_database_is_away():
    owner = process(UNREACHABLE)
    try:
        guard = InboundGuard(2, shared=owner.rates("down"))
        otlp = TokenBucketLimiter(2, shared=owner.rates("down"))
        for acquire in (guard.acquire_ip, otlp.acquire):
            assert [acquire("k"), acquire("k")] == [None, None]
            assert acquire("k") is not None  # never unlimited
    finally:
        owner.close()


# --- concurrency caps ------------------------------------------------------------------------------------------


@requires_pg
def test_two_processes_share_the_stream_caps(processes):
    scope = name()
    a, b = (streams(p, scope, max_global=2, max_per_principal=1) for p in processes)
    first = a.acquire("tenant:alice")
    assert first is not None
    assert b.acquire("tenant:alice") is None
    second = b.acquire("tenant:bob")
    assert second is not None
    assert a.acquire("tenant:carol") is None  # the global cap is the platform's, not the process's
    first.release()
    first.release()  # idempotent
    replacement = b.acquire("tenant:alice")
    assert replacement is not None
    assert a.acquire("tenant:carol") is None
    replacement.release()
    second.release()
    assert a.active == 0 and b.active == 0


@requires_pg
def test_a_refusal_by_the_other_process_leaves_no_local_slot_behind(processes):
    scope = name()
    a, b = (streams(p, scope, max_global=1, max_per_principal=1) for p in processes)
    held = a.acquire("t:alice")
    assert b.acquire("t:alice") is None
    assert b.active == 0
    held.release()


@requires_pg
def test_a_dead_process_slot_comes_back_when_its_lease_expires(sql):
    scope = name()
    # `crashed` never beats again within the test, as a killed process never does.
    crashed, survivor = process(lease_seconds=60, renew_every=3600), process()
    try:
        assert streams(crashed, scope, 1, 1).acquire("t:alice") is not None
        limiter = streams(survivor, scope, 1, 1)
        assert limiter.acquire("t:alice") is None
        sql("UPDATE concurrency_leases SET expires_at = now() - interval '1 second' WHERE scope = :s", s=scope)
        held = limiter.acquire("t:alice")
        assert held is not None
        held.release()
    finally:
        survivor.close()
        crashed.close()


@requires_pg
def test_the_heartbeat_keeps_a_held_lease_alive(sql):
    scope = name()
    owner = process(lease_seconds=600, renew_every=0.05)
    try:
        held = streams(owner, scope, 1, 1).acquire("t:alice")
        sql("UPDATE concurrency_leases SET expires_at = now() + interval '1 second' WHERE scope = :s", s=scope)
        until(lambda: sql(
            "SELECT count(*) FROM concurrency_leases WHERE scope = :s AND expires_at > now() + interval '500 seconds'",
            s=scope,
        )[0][0] == 1)
        held.release()
        until(lambda: sql("SELECT count(*) FROM concurrency_leases WHERE scope = :s", s=scope)[0][0] == 0)
    finally:
        owner.close()


@requires_pg
def test_closing_a_process_gives_its_slots_back(sql):
    scope = name()
    owner = process()
    assert streams(owner, scope, 5, 5).acquire("t:alice") is not None
    owner.close()
    assert sql("SELECT count(*) FROM concurrency_leases WHERE scope = :s", s=scope)[0][0] == 0


@requires_pg
def test_a_release_on_the_event_loop_is_seen_by_the_next_acquire(processes):
    scope = name()
    limiter = streams(processes[0], scope, 1, 1)

    async def scenario() -> None:
        for _ in range(20):
            lease = await limiter.acquire_async("t:alice")
            assert lease is not None
            lease.release()  # from the loop, as a stream's `finally` does

    asyncio.run(scenario())
    until(lambda: streams(processes[1], scope, 1, 1).acquire("t:bob") is not None)


@requires_pg
def test_a_cancelled_acquire_gives_back_what_it_gets(processes, sql):
    scope = name()
    limiter = streams(processes[0], scope, 1, 1)
    store = processes[0]._leases._store
    entered, go = threading.Event(), threading.Event()
    real = store.acquire

    def slow(*args, **kwargs):
        entered.set()
        assert go.wait(10)
        return real(*args, **kwargs)

    store.acquire = slow

    async def scenario() -> None:
        attempt = asyncio.create_task(limiter.acquire_async("t:alice"))
        await asyncio.to_thread(entered.wait, 10)
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attempt
        go.set()
        end = asyncio.get_running_loop().time() + 15
        while limiter.active or sql("SELECT count(*) FROM concurrency_leases WHERE scope = :s", s=scope)[0][0]:
            assert asyncio.get_running_loop().time() < end, "the abandoned slot was never given back"
            await asyncio.sleep(0.02)

    asyncio.run(scenario())


def test_stream_slots_fail_open_to_the_per_process_caps():
    owner = process(UNREACHABLE)
    try:
        limiter = streams(owner, "down", 1, 1)
        held = limiter.acquire("t:alice")
        assert held is not None and limiter.acquire("t:alice") is None
        held.release()
        assert limiter.active == 0
    finally:
        owner.close()


def test_slots_that_fail_closed_refuse_when_the_database_is_away():
    owner = process(UNREACHABLE)
    try:
        limiter = streams(owner, "down", 5, 5, fail_open=False)
        assert limiter.acquire("t:alice") is None
        assert limiter.active == 0
    finally:
        owner.close()


# --- two apps (two API processes) ------------------------------------------------------------------------------


@pytest.fixture
def two_apps(monkeypatch):
    if not (PG_URL or "").startswith("postgresql"):
        pytest.skip("needs Postgres")
    monkeypatch.setenv("EAP_RATE_LIMIT_BACKEND", "shared")
    apps = [create_app(database_url=PG_URL) for _ in range(2)]
    with TestClient(apps[0]) as a, TestClient(apps[1]) as b:
        yield apps, (a, b)
    for app in apps:
        app.state.database_engine.dispose()


def test_two_apps_share_every_limiter(two_apps, monkeypatch):
    from eap_api import deps

    (a, b), _ = two_apps
    # A tenant-and-run-unique key: the scopes are the product's, so other tests may have rows in them.
    key = name()
    monkeypatch.setenv("EAP_OTLP_RATE_LIMIT_PER_MINUTE", "1")
    guards = [
        (lambda app: deps.webhook_guard_of(app).acquire_trigger(key, 1)),
        (lambda app: deps.external_guard_of(app, 120).acquire_key(key, 1)),
        (lambda app: deps.otlp_limiter_of(app).acquire(key)),
    ]
    for take in guards:
        assert take(a) is None
        assert take(b) is not None
    limiters = [
        deps.stream_limiter_of,
        deps.mcp_limiter_of,
        lambda app: deps.external_limiter_of(app, 200, 1),
    ]
    for of in limiters:
        held = []
        while (lease := of(a).acquire(key)) is not None:
            held.append(lease)
        assert held and of(b).acquire(key) is None
        for lease in held:
            lease.release()
        again = of(b).acquire(key)
        assert again is not None
        again.release()


def test_a_stream_held_in_one_process_counts_in_the_other(two_apps, monkeypatch):
    from eap_api import deps
    from eap_api.launcher import DBOSRunLauncher, LauncherSettings

    from .test_runs import FakeDBOSClient, make_agent, start

    monkeypatch.setenv("EAP_SSE_MAX_STREAMS_PER_PRINCIPAL", "1")
    (a, b), (client_a, client_b) = two_apps
    a.dependency_overrides[deps.get_run_launcher] = lambda: DBOSRunLauncher(
        LauncherSettings("postgresql://unused/x", "dbos", "m1-test"), client=FakeDBOSClient()
    )
    tenant = f"t{uuid.uuid4().hex[:10]}"
    headers = {"Authorization": f"Bearer dev:{tenant}:alice"}
    agent_id = make_agent(client_a, headers)
    run_id = start(client_a, headers, agent_id).json()["run_id"]
    held = deps.stream_limiter_of(a).acquire(f"{tenant}:alice")
    assert held is not None
    try:
        assert client_b.get(f"/api/v1/runs/{run_id}/stream", headers=headers).status_code == 429
    finally:
        held.release()


def test_the_external_call_cap_fails_closed_and_the_others_open(monkeypatch):
    if not (PG_URL or "").startswith("postgresql"):
        pytest.skip("needs Postgres")
    from eap_api import deps

    monkeypatch.setenv("EAP_RATE_LIMIT_BACKEND", "shared")
    app = create_app(database_url=PG_URL)
    shared = deps.shared_limits_of(app)

    def away(*args, **kwargs):
        raise ConnectionError("the database is away")

    monkeypatch.setattr(shared._leases._store, "acquire", away)
    assert deps.external_limiter_of(app, 5, 5).acquire("t:key") is None
    for limiter in (deps.stream_limiter_of(app), deps.mcp_limiter_of(app)):
        lease = limiter.acquire("t:key")
        assert lease is not None
        lease.release()
    deps.close_limiters(app)
    app.state.database_engine.dispose()


def test_an_unknown_backend_refuses_to_start(monkeypatch):
    monkeypatch.setenv("EAP_RATE_LIMIT_BACKEND", "redis")
    with pytest.raises(LimitConfigError):
        create_app(database_url=PG_URL or UNREACHABLE)
