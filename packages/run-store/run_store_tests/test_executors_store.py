"""`ExecutorStore`: worker executor heartbeats and the exclusive claim a takeover holds (migration 0045)."""

from __future__ import annotations

import threading
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_run_store import ExecutorStore

STALE = timedelta(seconds=60)


@pytest.fixture
def scope(engine):
    """A DBOS system schema name no other test uses; its rows are removed after."""
    name = f"scope_{uuid4().hex[:10]}"
    yield name
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM worker_executors WHERE system_schema = :s"), {"s": name})


@pytest.fixture
def store(engine):
    return ExecutorStore(engine)


def _age(engine, scope: str, executor_id: str, seconds: int) -> None:
    with engine.begin() as conn:
        done = conn.execute(
            text(
                "UPDATE worker_executors SET last_seen_at = clock_timestamp() - make_interval(secs => :n)"
                " WHERE system_schema = :s AND executor_id = :e"
            ),
            {"n": seconds, "s": scope, "e": executor_id},
        )
        assert done.rowcount >= 1


def test_a_beat_registers_the_executor_and_later_beats_move_it_forward(store, scope):
    first = store.beat(scope, "v1", "worker-0")
    second = store.beat(scope, "v1", "worker-0")
    assert second > first
    assert store.stale(scope, "v1", stale_after=STALE) == []


def test_stale_lists_only_old_heartbeats_of_the_same_scope_and_version(engine, store, scope):
    for executor_id, version in (("old", "v1"), ("fresh", "v1"), ("self", "v1"), ("other-version", "v2")):
        store.beat(scope, version, executor_id)
    for executor_id in ("old", "self", "other-version"):
        _age(engine, scope, executor_id, 120)

    assert store.stale(scope, "v1", stale_after=STALE, exclude="self") == ["old"]
    assert store.stale(f"{scope}_elsewhere", "v1", stale_after=STALE) == []


def test_a_fresh_executor_cannot_be_claimed(store, scope):
    store.beat(scope, "v1", "worker-0")
    with store.claim(scope, "v1", "worker-0", stale_after=STALE) as claim:
        assert claim is None
    with store.claim(scope, "v1", "never-seen", stale_after=STALE) as claim:
        assert claim is None


def test_only_one_claimer_holds_a_dead_executor(engine, store, scope):
    store.beat(scope, "v1", "worker-2")
    _age(engine, scope, "worker-2", 120)

    with store.claim(scope, "v1", "worker-2", stale_after=STALE) as claim:
        assert claim is not None
        assert claim.silent_for >= timedelta(seconds=120)
        with ExecutorStore(engine).claim(scope, "v1", "worker-2", stale_after=STALE) as other:
            assert other is None

    # Released, and still silent: the next sweep may try again.
    with store.claim(scope, "v1", "worker-2", stale_after=STALE) as claim:
        assert claim is not None


def test_a_returning_executor_waits_for_the_claim_to_end(engine, store, scope):
    store.beat(scope, "v1", "worker-2")
    _age(engine, scope, "worker-2", 120)
    returned = threading.Event()

    def come_back() -> None:
        ExecutorStore(engine).beat(scope, "v1", "worker-2")
        returned.set()

    with store.claim(scope, "v1", "worker-2", stale_after=STALE) as claim:
        assert claim is not None
        thread = threading.Thread(target=come_back, daemon=True)
        thread.start()
        assert not returned.wait(0.5), "the heartbeat must wait while the executor is being taken over"
    assert returned.wait(30)
    thread.join(30)
    with store.claim(scope, "v1", "worker-2", stale_after=STALE) as claim:
        assert claim is None  # fresh again


def test_forget_removes_the_claimed_row(engine, store, scope):
    store.beat(scope, "v1", "worker-9")
    _age(engine, scope, "worker-9", 120)
    with store.claim(scope, "v1", "worker-9", stale_after=STALE) as claim:
        claim.forget()
    assert store.stale(scope, "v1", stale_after=STALE) == []


def test_a_claim_whose_takeover_fails_leaves_the_row(engine, store, scope):
    store.beat(scope, "v1", "worker-2")
    _age(engine, scope, "worker-2", 120)
    with pytest.raises(RuntimeError, match="boom"):
        with store.claim(scope, "v1", "worker-2", stale_after=STALE) as claim:
            claim.forget()
            raise RuntimeError("boom")
    assert store.stale(scope, "v1", stale_after=STALE) == ["worker-2"]
