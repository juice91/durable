"""Taking over the runs of a worker that is gone (eap_worker.executor_takeover): settings, which
executors a sweep recovers, and when a sweeper may not judge others at all.

The real two-process takeover is test_executor_takeover_e2e.py."""

from __future__ import annotations

import time
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from eap_run_store import ExecutorStore
from eap_worker.executor_takeover import (
    ExecutorTakeoverConfig,
    ExecutorTakeoverConfigError,
    ExecutorLiveness,
)
from worker_tests.conftest import APP_DB_URL, wait_for

# Seconds. A sweeper must have beaten without a gap for STALE before it judges anybody.
CONFIG = ExecutorTakeoverConfig(heartbeat_seconds=0.2, stale_seconds=2.0, sweep_seconds=0.2)


@pytest.fixture(scope="module")
def engine():
    eng = create_engine(APP_DB_URL)
    yield eng
    eng.dispose()


@pytest.fixture
def scope(engine):
    name = f"takeover_{uuid4().hex[:10]}"
    yield name
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM worker_executors WHERE system_schema = :s"), {"s": name})


class FakeDbos:
    """Pending runs per executor id, as DBOS would list and re-enqueue them."""

    def __init__(self, **pending: int) -> None:
        self.runs = {name.replace("_", "-"): count for name, count in pending.items()}
        self.recovered: list[str] = []
        self.failing: set[str] = set()

    def pending(self, executor_id: str) -> int:
        return self.runs.get(executor_id, 0)

    def recover(self, executor_id: str) -> None:
        if executor_id in self.failing:
            raise RuntimeError("system database unavailable")
        self.recovered.append(executor_id)
        self.runs[executor_id] = 0


def _liveness(engine, scope, dbos: FakeDbos, *, executor_id="worker-0", config=CONFIG) -> ExecutorLiveness:
    return ExecutorLiveness(
        ExecutorStore(engine), scope=scope, app_version="v1", executor_id=executor_id, config=config,
        pending=dbos.pending, recover=dbos.recover,
    )


def _silence(engine, scope, executor_id: str, seconds: int = 600, app_version: str = "v1") -> None:
    """An executor whose last heartbeat is `seconds` old."""
    ExecutorStore(engine).beat(scope, app_version, executor_id)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE worker_executors SET last_seen_at = clock_timestamp() - make_interval(secs => :n)"
                " WHERE system_schema = :s AND executor_id = :e AND app_version = :v"
            ),
            {"n": seconds, "s": scope, "e": executor_id, "v": app_version},
        )


def _rows(engine, scope) -> set[str]:
    with engine.connect() as conn:
        return set(
            conn.execute(
                text("SELECT executor_id FROM worker_executors WHERE system_schema = :s"), {"s": scope}
            ).scalars()
        )


def _sweep_when_healthy(liveness: ExecutorLiveness) -> list[str]:
    """Beat steadily until the sweeper trusts itself enough to recover something."""

    def tick() -> list[str]:
        liveness.beat()
        return liveness.sweep_once()

    return wait_for(tick, timeout=60, interval=0.2, what="a takeover")


def _healthy(liveness: ExecutorLiveness) -> None:
    def tick() -> bool:
        liveness.beat()
        return liveness.trusts_itself()

    wait_for(tick, timeout=60, interval=0.2, what="a healthy sweeper")


def test_settings_default_to_a_few_minutes():
    config = ExecutorTakeoverConfig.from_env({})
    assert (config.heartbeat_seconds, config.stale_seconds, config.sweep_seconds) == (15.0, 180.0, 30.0)
    assert config.takeover


def test_settings_come_from_the_environment():
    config = ExecutorTakeoverConfig.from_env({
        "EAP_EXECUTOR_HEARTBEAT_SECONDS": "5", "EAP_EXECUTOR_STALE_SECONDS": "90",
        "EAP_EXECUTOR_SWEEP_SECONDS": "10", "EAP_EXECUTOR_TAKEOVER": "off",
    })
    assert (config.heartbeat_seconds, config.stale_seconds, config.sweep_seconds) == (5.0, 90.0, 10.0)
    assert not config.takeover


@pytest.mark.parametrize(
    "env",
    [
        {"EAP_EXECUTOR_HEARTBEAT_SECONDS": "0"},
        {"EAP_EXECUTOR_STALE_SECONDS": "soon"},
        {"EAP_EXECUTOR_SWEEP_SECONDS": "-1"},
        {"EAP_EXECUTOR_STALE_SECONDS": "inf"},
        {"EAP_EXECUTOR_STALE_SECONDS": "nan"},
        {"EAP_EXECUTOR_TAKEOVER": "maybe"},
        # A threshold under three heartbeats would take over a worker that missed one beat.
        {"EAP_EXECUTOR_HEARTBEAT_SECONDS": "60", "EAP_EXECUTOR_STALE_SECONDS": "120"},
    ],
)
def test_unusable_settings_fail_the_start(env):
    with pytest.raises(ExecutorTakeoverConfigError):
        ExecutorTakeoverConfig.from_env(env)


def test_a_sweep_recovers_the_silent_executor_and_leaves_the_live_one(engine, scope):
    dbos = FakeDbos(worker_1=3, worker_2=2)
    sweeper = _liveness(engine, scope, dbos)
    _silence(engine, scope, "worker-2")
    peer = _liveness(engine, scope, dbos, executor_id="worker-1")

    def tick() -> list[str]:
        peer.beat()  # slow, but alive: it keeps beating
        sweeper.beat()
        return sweeper.sweep_once()

    assert wait_for(tick, timeout=60, interval=0.2, what="a takeover") == ["worker-2"]
    for _ in range(3):
        assert tick() == []
    assert dbos.recovered == ["worker-2"]
    assert dbos.runs["worker-1"] == 3


def test_a_sweeper_that_just_started_takes_nothing_over(engine, scope):
    """After a restart of every worker (a deploy, a database outage) all rows look old until their
    owners beat again: a sweeper waits one threshold before it judges."""
    dbos = FakeDbos(worker_2=1)
    sweeper = _liveness(engine, scope, dbos)
    _silence(engine, scope, "worker-2")
    sweeper.beat()
    assert not sweeper.trusts_itself()
    assert sweeper.sweep_once() == []
    assert dbos.recovered == []


def test_a_gap_in_the_own_heartbeat_starts_the_wait_again(engine, scope):
    dbos = FakeDbos()
    sweeper = _liveness(engine, scope, dbos)
    _healthy(sweeper)
    time.sleep(CONFIG.stale_seconds * 0.75)  # more than half the threshold without a beat
    assert not sweeper.trusts_itself()
    sweeper.beat()
    assert not sweeper.trusts_itself()
    _silence(engine, scope, "worker-2")
    dbos.runs["worker-2"] = 1
    assert sweeper.sweep_once() == []


def test_only_the_running_application_version_is_recovered(engine, scope):
    dbos = FakeDbos(worker_1=1, worker_2=1)
    sweeper = _liveness(engine, scope, dbos)
    _silence(engine, scope, "worker-1", app_version="v0")
    _silence(engine, scope, "worker-2")
    assert _sweep_when_healthy(sweeper) == ["worker-2"]
    assert dbos.recovered == ["worker-2"]


def test_a_failed_recovery_is_retried_and_does_not_stop_the_others(engine, scope):
    dbos = FakeDbos(worker_1=1, worker_2=1)
    dbos.failing = {"worker-1"}
    sweeper = _liveness(engine, scope, dbos)
    _silence(engine, scope, "worker-1")
    _silence(engine, scope, "worker-2")
    assert _sweep_when_healthy(sweeper) == ["worker-2"]
    dbos.failing = set()
    sweeper.beat()
    assert sweeper.sweep_once() == ["worker-1"]


def test_a_silent_executor_with_nothing_pending_is_left_then_forgotten(engine, scope):
    dbos = FakeDbos()
    sweeper = _liveness(engine, scope, dbos)
    _silence(engine, scope, "recent", seconds=600)
    _silence(engine, scope, "long-gone", seconds=8 * 24 * 3600)
    _healthy(sweeper)
    assert sweeper.sweep_once() == []
    assert dbos.recovered == []
    assert _rows(engine, scope) == {"worker-0", "recent"}


def test_the_heartbeat_and_sweep_threads_take_over_and_stop(engine, scope):
    dbos = FakeDbos(worker_2=1)
    liveness = _liveness(engine, scope, dbos)
    _silence(engine, scope, "worker-2")
    liveness.start_heartbeat()
    liveness.start_sweep()
    try:
        wait_for(lambda: dbos.recovered == ["worker-2"], timeout=60, what="the sweep thread's takeover")
    finally:
        liveness.stop()
    assert not any(thread.is_alive() for thread in liveness.threads)


def test_with_takeover_off_the_worker_still_beats_but_never_sweeps(engine, scope):
    config = ExecutorTakeoverConfig(heartbeat_seconds=0.2, stale_seconds=2.0, sweep_seconds=0.2, takeover=False)
    liveness = _liveness(engine, scope, FakeDbos(), config=config)
    liveness.start_heartbeat()
    liveness.start_sweep()
    try:
        assert len(liveness.threads) == 1
        wait_for(lambda: "worker-0" in _rows(engine, scope), timeout=30, what="a heartbeat")
    finally:
        liveness.stop()
