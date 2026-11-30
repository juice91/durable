"""The rate buckets and concurrency leases that every API process shares (migration 0046)."""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, event, text

from eap_run_store.limits import ConcurrencyLeaseStore, Lease, RateBucketStore, limiter_engine

PG_URL = os.environ.get("EAP_TEST_DATABASE_URL") or ""
pytestmark = pytest.mark.skipif(not PG_URL.startswith("postgresql"), reason="needs Postgres")


@pytest.fixture
def engines():
    """Two engines of their own, as two API processes have."""
    made = [limiter_engine(PG_URL), limiter_engine(PG_URL)]
    yield made
    for engine in made:
        engine.dispose()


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


def lease(scope: str, key: str = "k") -> Lease:
    return Lease(uuid.uuid4(), scope, key)


def statements_of(engine) -> list[str]:
    seen: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda conn, cursor, statement, *a: seen.append(statement))
    return seen


# --- rate buckets ----------------------------------------------------------------------------------------------


def test_two_processes_share_one_bucket(engines):
    a, b = (RateBucketStore(e) for e in engines)
    scope = name()
    assert [a.take(scope, "k", 4), b.take(scope, "k", 4), a.take(scope, "k", 4), b.take(scope, "k", 4)] == [None] * 4
    wait = a.take(scope, "k", 4)
    assert wait is not None and 0 < wait <= 15  # one token per 15 s
    assert b.take(scope, "k", 4) is not None


def test_keys_and_scopes_have_their_own_buckets(engines):
    store = RateBucketStore(engines[0])
    scope = name()
    assert store.take(scope, "a", 1) is None and store.take(scope, "a", 1) is not None
    assert store.take(scope, "b", 1) is None
    assert store.take(name(), "a", 1) is None


def test_a_bucket_refills_with_database_time_up_to_its_capacity(engines, sql):
    store = RateBucketStore(engines[0])
    scope = name()
    assert [store.take(scope, "k", 2) for _ in range(2)] == [None, None]
    assert store.take(scope, "k", 2) is not None
    sql("UPDATE rate_limit_buckets SET updated_at = updated_at - interval '1 hour' WHERE scope = :s", s=scope)
    assert [store.take(scope, "k", 2) for _ in range(2)] == [None, None]  # an hour refills 2, never 120
    assert store.take(scope, "k", 2) is not None


def test_a_lower_limit_takes_effect_at_once(engines):
    store = RateBucketStore(engines[0])
    scope = name()
    assert store.take(scope, "k", 100) is None
    assert [store.take(scope, "k", 1) is None for _ in range(2)] == [True, False]


def test_concurrent_takes_across_processes_admit_exactly_the_limit(engines):
    stores = [RateBucketStore(e) for e in engines]
    scope = name()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: stores[i % 2].take(scope, "k", 10), range(60)))
    # 60 takes finish in far less than the 6 s one token takes to come back.
    assert sum(r is None for r in results) == 10


def test_a_check_is_one_statement(engines):
    store = RateBucketStore(engines[0])
    store.take(name(), "k", 5)  # connect (and the connection's own setup) first
    seen = statements_of(engines[0])
    store.take(name(), "k", 5)
    assert len(seen) == 1


def test_prune_drops_only_idle_buckets(engines, sql):
    store = RateBucketStore(engines[0])
    old, fresh = name(), name()
    store.take(old, "k", 5)
    store.take(fresh, "k", 5)
    sql("UPDATE rate_limit_buckets SET updated_at = updated_at - interval '1 hour' WHERE scope = :s", s=old)
    assert store.prune(600) >= 1
    left = {row[0] for row in sql("SELECT scope FROM rate_limit_buckets WHERE scope IN (:a, :b)", a=old, b=fresh)}
    assert left == {fresh}


# --- concurrency leases ----------------------------------------------------------------------------------------


def test_two_processes_share_the_per_key_and_global_caps(engines):
    a, b = (ConcurrencyLeaseStore(e) for e in engines)
    scope = name()
    first = lease(scope, "alice")
    assert a.acquire(first, max_global=2, max_per_key=1, ttl_seconds=60)
    assert not b.acquire(lease(scope, "alice"), max_global=2, max_per_key=1, ttl_seconds=60)
    assert b.acquire(lease(scope, "bob"), max_global=2, max_per_key=1, ttl_seconds=60)
    assert not a.acquire(lease(scope, "carol"), max_global=2, max_per_key=1, ttl_seconds=60)
    assert a.acquire(lease(name(), "carol"), max_global=2, max_per_key=1, ttl_seconds=60)  # another scope
    b.release([first.id])
    assert b.acquire(lease(scope, "alice"), max_global=2, max_per_key=1, ttl_seconds=60)


def test_concurrent_acquires_across_processes_never_pass_the_cap(engines):
    stores = [ConcurrencyLeaseStore(e) for e in engines]
    scope = name()
    with ThreadPoolExecutor(max_workers=10) as pool:
        won = list(pool.map(
            lambda i: stores[i % 2].acquire(lease(scope, f"k{i % 3}"), max_global=5, max_per_key=2, ttl_seconds=60),
            range(60),
        ))
    assert sum(won) == 5


def test_an_expired_lease_frees_its_slot(engines, sql):
    a, b = (ConcurrencyLeaseStore(e) for e in engines)
    scope = name()
    dead = lease(scope)
    assert a.acquire(dead, max_global=1, max_per_key=1, ttl_seconds=60)
    assert not b.acquire(lease(scope), max_global=1, max_per_key=1, ttl_seconds=60)
    sql("UPDATE concurrency_leases SET expires_at = now() - interval '1 second' WHERE id = :i", i=dead.id)
    assert b.acquire(lease(scope), max_global=1, max_per_key=1, ttl_seconds=60)
    assert sql("SELECT count(*) FROM concurrency_leases WHERE scope = :s", s=scope)[0][0] == 1  # the dead row is gone


def test_renew_moves_the_expiry_and_restores_a_lost_lease(engines, sql):
    store = ConcurrencyLeaseStore(engines[0])
    scope = name()
    kept, lost = lease(scope, "a"), lease(scope, "b")
    for held in (kept, lost):
        assert store.acquire(held, max_global=5, max_per_key=1, ttl_seconds=5)
    sql("DELETE FROM concurrency_leases WHERE id = :i", i=lost.id)
    store.renew([kept, lost], ttl_seconds=600)
    rows = sql(
        "SELECT id, key_hash, expires_at > now() + interval '500 seconds' FROM concurrency_leases WHERE scope = :s", s=scope
    )
    assert sorted((str(r[0]), r[1], r[2]) for r in rows) == sorted(
        [(str(kept.id), "a", True), (str(lost.id), "b", True)]
    )


def test_acquire_renew_and_release_are_one_statement_each(engines):
    store = ConcurrencyLeaseStore(engines[0])
    scope = name()
    store.release([uuid.uuid4()])
    seen = statements_of(engines[0])
    held = lease(scope)
    store.acquire(held, max_global=5, max_per_key=5, ttl_seconds=60)
    store.renew([held], ttl_seconds=60)
    store.release([held.id])
    assert len(seen) == 3


def test_the_limiter_engine_bounds_a_statement(engines):
    with engines[0].connect() as conn:
        assert conn.execute(text("SHOW statement_timeout")).scalar_one() == "2s"
