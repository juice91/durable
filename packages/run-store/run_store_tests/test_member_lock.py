"""The cross-process lock of member writes: one holder per tenant across engines (stand-ins for API replicas)."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_run_store.member_lock import MemberWriteLock

PG_URL = os.environ.get("EAP_TEST_DATABASE_URL") or ""
pytestmark = pytest.mark.skipif(not PG_URL.startswith("postgresql"), reason="advisory locks require Postgres")


@pytest.fixture
def engines():
    made = [create_engine(PG_URL), create_engine(PG_URL)]
    yield made
    for engine in made:
        engine.dispose()


def tenant() -> str:
    return f"t-{uuid.uuid4().hex}"  # advisory locks are database-wide: never share a tenant id between tests


def test_one_holder_per_tenant_across_engines_until_released(engines):
    first, second = (MemberWriteLock(e) for e in engines)
    name = tenant()
    held = first.try_acquire(name)
    assert held is not None
    assert second.try_acquire(name) is None
    assert first.try_acquire(name) is None  # not re-entrant in the same process either
    held.release()
    again = second.try_acquire(name)
    assert again is not None
    again.release()


def test_tenants_do_not_block_each_other(engines):
    first, second = (MemberWriteLock(e) for e in engines)
    a, b = first.try_acquire(tenant()), second.try_acquire(tenant())
    assert a is not None and b is not None
    a.release()
    b.release()


def test_a_busy_or_released_attempt_keeps_no_connection(engines):
    first, second = (MemberWriteLock(e) for e in engines)
    name = tenant()
    held = first.try_acquire(name)
    assert held is not None
    assert second.try_acquire(name) is None
    assert engines[1].pool.checkedout() == 0
    held.release()
    assert engines[0].pool.checkedout() == 0


def test_the_holders_of_one_process_are_capped(engines):
    lock = MemberWriteLock(engines[0], max_holders=1)
    held = lock.try_acquire(tenant())
    assert held is not None
    assert lock.try_acquire(tenant()) is None  # the pool is protected: another tenant waits for a slot
    held.release()
    other = lock.try_acquire(tenant())
    assert other is not None
    other.release()


def test_the_holding_transaction_outlives_a_short_server_idle_timeout(engines):
    """The server must not drop the lock while the (bounded) member write runs, whatever its default is."""
    lock = MemberWriteLock(engines[0], idle_timeout_seconds=120)
    held = lock.try_acquire(tenant())
    assert held is not None
    assert held.connection.execute(text("SHOW idle_in_transaction_session_timeout")).scalar() == "2min"
    held.release()


def test_a_dead_connection_releases_the_lock_and_the_slot(engines):
    lock = MemberWriteLock(engines[0], max_holders=1)
    name = tenant()
    held = lock.try_acquire(name)
    assert held is not None
    pid = held.connection.execute(text("SELECT pg_backend_pid()")).scalar()
    with engines[1].connect() as admin:
        admin.execute(text("SELECT pg_terminate_backend(:p, 5000)"), {"p": pid})
    held.release()  # does not raise
    again = lock.try_acquire(name)
    assert again is not None
    again.release()


def test_an_unreachable_database_raises_and_frees_the_slot():
    engine = create_engine("postgresql+psycopg://nobody:nothing@127.0.0.1:1/none")
    lock = MemberWriteLock(engine, max_holders=1)
    for _ in range(2):  # a second call raises too: the slot was freed, it does not read as busy
        with pytest.raises(Exception, match="(?i)connection"):
            lock.try_acquire(tenant())
    engine.dispose()
