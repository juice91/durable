"""Take over the runs of a worker that is gone (a scale-down, a lost pod).

DBOS recovers a PENDING workflow only for the executor id that owns it, and 3.5.0 has no liveness of
its own without Conductor. So every worker records a heartbeat (`worker_executors`, eap_run_store
ExecutorStore) and sweeps for executors of its own system schema and application version that have
been silent for EAP_EXECUTOR_STALE_SECONDS. For each, under the row's claim (one worker only), it
runs DBOS's own recovery for that executor id: every PENDING workflow goes back to its queue (DBOS's
internal queue when it had none), is dequeued once by a live worker, and replays its checkpointed
steps.

Safety:
- A slow worker is not a silent one: the heartbeat has its own thread and database connections, so
  busy runs, a blocked event loop or an exhausted application pool do not stop it.
- A sweeper judges others only after beating without a gap for one threshold, so a database outage
  or a restart of all workers takes nothing from a worker that is about to beat again.
- A worker that was judged gone and was not (paused, cut off) cannot record anything for a workflow
  that was taken over: re-enqueueing clears DBOS's ownership token and its next write is refused. As
  after any crash, a step that was running there is at-least-once (the side-effect ledger decides).
- A returning executor waits for a running takeover before its heartbeat counts, and DBOS's
  recovery only moves workflows that are still PENDING under the old id.

Settings: EAP_EXECUTOR_HEARTBEAT_SECONDS (15), EAP_EXECUTOR_STALE_SECONDS (180, at least three
heartbeats), EAP_EXECUTOR_SWEEP_SECONDS (30), EAP_EXECUTOR_TAKEOVER (`on` | `off`: this worker
still beats, but never takes another's runs).
"""

from __future__ import annotations

import logging
import math
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from dbos import DBOS
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine

from eap_run_store import ExecutorStore

from eap_worker.dbos_private import recover_pending_workflows

log = logging.getLogger("eap_worker.executor_takeover")

HEARTBEAT_ENV = "EAP_EXECUTOR_HEARTBEAT_SECONDS"
STALE_ENV = "EAP_EXECUTOR_STALE_SECONDS"
SWEEP_ENV = "EAP_EXECUTOR_SWEEP_SECONDS"
TAKEOVER_ENV = "EAP_EXECUTOR_TAKEOVER"
DEFAULT_HEARTBEAT_SECONDS = 15.0
DEFAULT_STALE_SECONDS = 180.0
DEFAULT_SWEEP_SECONDS = 30.0
# A silent executor with nothing pending is forgotten after this long.
FORGET_AFTER = timedelta(days=7)
CONNECT_TIMEOUT_SECONDS = 5
STOP_JOIN_SECONDS = 10.0


class ExecutorTakeoverConfigError(ValueError):
    def __init__(self, name: str, problem: str) -> None:
        super().__init__(name, problem)
        self.name, self.problem = name, problem

    def __str__(self) -> str:
        return f"{self.name}: {self.problem}"


def _seconds(env: Mapping[str, str], name: str, default: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and value > 0):
        raise ExecutorTakeoverConfigError(name, f"must be a positive number of seconds, not {raw!r}")
    return value


@dataclass(frozen=True)
class ExecutorTakeoverConfig:
    heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS
    stale_seconds: float = DEFAULT_STALE_SECONDS
    sweep_seconds: float = DEFAULT_SWEEP_SECONDS
    takeover: bool = True

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "ExecutorTakeoverConfig":
        env = os.environ if environ is None else environ
        heartbeat = _seconds(env, HEARTBEAT_ENV, DEFAULT_HEARTBEAT_SECONDS)
        stale = _seconds(env, STALE_ENV, DEFAULT_STALE_SECONDS)
        if stale < 3 * heartbeat:
            raise ExecutorTakeoverConfigError(
                STALE_ENV, f"must be at least three times {HEARTBEAT_ENV} ({heartbeat:g}), not {stale:g}"
            )
        takeover = (env.get(TAKEOVER_ENV) or "on").strip().lower()
        if takeover not in ("on", "off"):
            raise ExecutorTakeoverConfigError(TAKEOVER_ENV, f"must be 'on' or 'off', not {takeover!r}")
        return cls(
            heartbeat_seconds=heartbeat, stale_seconds=stale,
            sweep_seconds=_seconds(env, SWEEP_ENV, DEFAULT_SWEEP_SECONDS), takeover=takeover == "on",
        )


def liveness_engine(database_url: str, config: ExecutorTakeoverConfig) -> Engine:
    """Two connections of their own (the heartbeat's and the sweep's), so a worker whose application
    pool is busy still beats. A statement or an idle claim older than the threshold is ended by
    Postgres, so a hung worker cannot hold an executor's claim for good."""
    engine = create_engine(
        database_url, pool_size=2, max_overflow=0, pool_pre_ping=True,
        pool_timeout=config.heartbeat_seconds + CONNECT_TIMEOUT_SECONDS,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )
    limit_ms = max(1000, int(config.stale_seconds * 1000))

    @event.listens_for(engine, "connect")
    def _limits(connection, _record) -> None:
        autocommit = connection.autocommit
        connection.autocommit = True
        with connection.cursor() as cursor:
            cursor.execute(f"SET statement_timeout = {limit_ms}")
            cursor.execute(f"SET idle_in_transaction_session_timeout = {limit_ms}")
        connection.autocommit = autocommit

    return engine


def dbos_pending(app_version: str) -> Callable[[str], int]:
    def pending(executor_id: str) -> int:
        return len(DBOS.list_workflows(
            executor_id=executor_id, status="PENDING", app_version=app_version, load_input=False, load_output=False
        ))

    return pending


def dbos_recover(executor_id: str) -> None:
    # DBOS 3.5.0 has no public call for this (its admin server and Conductor use this one). It logs and
    # skips a workflow it cannot re-enqueue; the sweep counts what is still pending and retries.
    recover_pending_workflows([executor_id])


class ExecutorLiveness:
    """This worker's heartbeat and its sweep over silent executors."""

    def __init__(
        self,
        store: ExecutorStore,
        *,
        scope: str,
        app_version: str,
        executor_id: str,
        config: ExecutorTakeoverConfig,
        pending: Callable[[str], int] | None = None,
        recover: Callable[[str], None] = dbos_recover,
    ) -> None:
        self.store = store
        self.scope = scope
        self.app_version = app_version
        self.executor_id = executor_id
        self.config = config
        self._pending = pending or dbos_pending(app_version)
        self._recover = recover
        self._stale_after = timedelta(seconds=config.stale_seconds)
        self._lock = threading.Lock()
        self._healthy_since: datetime | None = None
        self._last_beat: datetime | None = None
        self._stop = threading.Event()
        self.threads: list[threading.Thread] = []

    def beat(self) -> None:
        seen = self.store.beat(self.scope, self.app_version, self.executor_id)
        with self._lock:
            if self._last_beat is None or seen - self._last_beat > self._stale_after / 2:
                self._healthy_since = seen
            self._last_beat = seen

    def trusts_itself(self) -> bool:
        """Whether this worker has beaten without a gap for one threshold (database clock), so a
        silent peer is silent by its own doing."""
        now = self.store.now()
        with self._lock:
            if self._healthy_since is None or self._last_beat is None:
                return False
            return now - self._last_beat <= self._stale_after / 2 and now - self._healthy_since >= self._stale_after

    def sweep_once(self) -> list[str]:
        """Recover the pending workflows of every silent executor this worker can claim; the ids taken over."""
        if not self.trusts_itself():
            return []
        taken: list[str] = []
        for executor_id in self.store.stale(
            self.scope, self.app_version, stale_after=self._stale_after, exclude=self.executor_id
        ):
            if self._stop.is_set():
                break
            try:
                if self._take_over(executor_id):
                    taken.append(executor_id)
            except Exception as exc:  # noqa: BLE001 - one executor's failure never stops the others
                log.warning("executor %s not taken over (%s); the next sweep retries", executor_id, type(exc).__name__)
        return taken

    def _take_over(self, executor_id: str) -> bool:
        with self.store.claim(self.scope, self.app_version, executor_id, stale_after=self._stale_after) as claim:
            if claim is None:
                return False  # it is back, or another worker is taking it over
            count = self._pending(executor_id)
            if count == 0:
                if claim.silent_for >= FORGET_AFTER:
                    claim.forget()
                return False
            # The row stays: if the executor is alive but cut off and picks up more runs, then dies,
            # a later sweep still finds them.
            self._recover(executor_id)
            left = self._pending(executor_id)
            if left:
                log.warning("executor %s: %d workflow(s) still pending; the next sweep retries", executor_id, left)
            if left >= count:
                return False
            log.warning(
                "took over %d pending workflow(s) of executor %s (application version %s), silent for %.0f s",
                count - left, executor_id, self.app_version, claim.silent_for.total_seconds(),
            )
            return True

    # ---- threads

    def start_heartbeat(self) -> None:
        self._start("eap-executor-heartbeat", self.config.heartbeat_seconds, self.beat)

    def start_sweep(self) -> None:
        if not self.config.takeover:
            log.info("executor takeover off: this worker takes over no other worker's runs")
            return
        self._start("eap-executor-sweep", self.config.sweep_seconds, self.sweep_once)

    def _start(self, name: str, interval: float, action: Callable[[], object]) -> None:
        def loop() -> None:
            while True:
                try:
                    action()
                except Exception as exc:  # noqa: BLE001 - the loop outlives a database outage
                    if not self._stop.is_set():
                        log.warning("%s failed (%s)", name, type(exc).__name__)
                if self._stop.wait(interval):
                    return

        thread = threading.Thread(target=loop, name=name, daemon=True)
        self.threads.append(thread)
        thread.start()

    def stop(self) -> None:
        self._stop.set()
        for thread in self.threads:
            thread.join(timeout=STOP_JOIN_SECONDS)


__all__ = [
    "ExecutorLiveness",
    "ExecutorTakeoverConfig",
    "ExecutorTakeoverConfigError",
    "liveness_engine",
]
