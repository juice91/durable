"""The cross-process lock of one trigger's run starts: it belongs to a transaction, so it holds through a
transaction-pooling proxy and a pooled connection can never come back still holding it."""

from __future__ import annotations

import os
import threading
import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_run_store import WebhookStore

PG_URL = os.environ.get("EAP_TEST_DATABASE_URL") or ""
pytestmark = pytest.mark.skipif(not PG_URL.startswith("postgresql"), reason="advisory locks require Postgres")

_TRY = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))")
# The backend that holds the advisory lock of key :k (a bigint key is split into classid and objid).
_HOLDER = text(
    "SELECT a.state, a.xact_start IS NOT NULL AS in_transaction FROM pg_locks l"
    " JOIN pg_stat_activity a ON a.pid = l.pid"
    " WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1"
    " AND ((l.classid::bigint << 32) | l.objid::bigint) = hashtextextended(:k, 0)"
)


@pytest.fixture
def engines():
    made = [create_engine(PG_URL), create_engine(PG_URL)]
    yield made
    for engine in made:
        engine.dispose()


def trigger() -> str:
    return str(uuid.uuid4())  # advisory locks are database-wide: never share a trigger id between tests


def _free(engine, trigger_id: str) -> bool:
    with engine.connect() as conn:  # the rollback on close releases what this probe took
        return bool(conn.execute(_TRY, {"k": f"webhook-start:{trigger_id}"}).scalar())


def test_the_lock_is_held_by_an_open_transaction(engines) -> None:
    store, name = WebhookStore(engines[0]), trigger()

    with store.serialize_starts(name):
        with engines[1].connect() as conn:
            holder = conn.execute(_HOLDER, {"k": f"webhook-start:{name}"}).one()
        assert (holder.state, holder.in_transaction) == ("idle in transaction", True)
        assert not _free(engines[1], name)

    assert _free(engines[1], name)
    assert engines[0].pool.checkedout() == 0


def test_a_failing_block_releases_the_lock(engines) -> None:
    store, name = WebhookStore(engines[0]), trigger()

    with pytest.raises(RuntimeError, match="boom"):
        with store.serialize_starts(name):
            raise RuntimeError("boom")

    assert _free(engines[1], name)
    assert engines[0].pool.checkedout() == 0


def test_another_replica_waits_for_the_holder(engines) -> None:
    store, name = WebhookStore(engines[0]), trigger()
    probe = engines[1].connect()
    entered = threading.Event()

    def start() -> None:
        with store.serialize_starts(name):
            entered.set()

    try:
        assert probe.execute(_TRY, {"k": f"webhook-start:{name}"}).scalar()  # another replica holds it
        waiter = threading.Thread(target=start, daemon=True)
        waiter.start()
        assert not entered.wait(0.3)
        probe.rollback()
        assert entered.wait(30)
        waiter.join(30)
        assert not waiter.is_alive()
    finally:
        probe.close()
