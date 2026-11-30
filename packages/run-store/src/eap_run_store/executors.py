"""Worker executor heartbeats (`worker_executors`, migration 0045).

One row per (DBOS system schema, application version, executor id). Not tenant data: an executor is a
worker process of the platform. Every time is the database's clock, so workers' own clocks do not matter.

A takeover holds the dead executor's row lock (`claim`): only one worker recovers it, and an executor
that comes back waits for the takeover to end before its heartbeat counts again.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import DateTime, PrimaryKeyConstraint, String, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Mapped, mapped_column

from eap_run_store.store import Base


class WorkerExecutorModel(Base):
    __tablename__ = "worker_executors"

    system_schema: Mapped[str] = mapped_column("system_schema", String, nullable=False)
    app_version: Mapped[str] = mapped_column("app_version", String, nullable=False)
    executor_id: Mapped[str] = mapped_column("executor_id", String, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        "last_seen_at", DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        PrimaryKeyConstraint("system_schema", "app_version", "executor_id", name="worker_executors_pkey"),
    )


# clock_timestamp(), not now(): a beat that waited for a claim to end must not store the time it started waiting.
_BEAT = text(
    "INSERT INTO worker_executors (system_schema, app_version, executor_id, last_seen_at)"
    " VALUES (:s, :v, :e, clock_timestamp())"
    " ON CONFLICT (system_schema, app_version, executor_id) DO UPDATE SET last_seen_at = clock_timestamp()"
    " RETURNING last_seen_at"
)
_NOW = text("SELECT clock_timestamp()")
_STALE = text(
    "SELECT executor_id FROM worker_executors WHERE system_schema = :s AND app_version = :v"
    " AND executor_id <> :exclude AND last_seen_at < clock_timestamp() - :stale ORDER BY executor_id"
)
_CLAIM = text(
    "SELECT clock_timestamp() - last_seen_at FROM worker_executors"
    " WHERE system_schema = :s AND app_version = :v AND executor_id = :e"
    " AND last_seen_at < clock_timestamp() - :stale FOR UPDATE SKIP LOCKED"
)
_FORGET = text("DELETE FROM worker_executors WHERE system_schema = :s AND app_version = :v AND executor_id = :e")


@dataclass
class ExecutorClaim:
    """A dead executor this transaction holds."""

    _conn: Connection
    _key: dict[str, str]
    silent_for: timedelta

    def forget(self) -> None:
        """Delete the row (with the claim's transaction)."""
        self._conn.execute(_FORGET, self._key)


class ExecutorStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def beat(self, system_schema: str, app_version: str, executor_id: str) -> datetime:
        """Register the executor or move its heartbeat to now; returns the stored time."""
        with self.engine.begin() as conn:
            return conn.execute(_BEAT, {"s": system_schema, "v": app_version, "e": executor_id}).scalar_one()

    def now(self) -> datetime:
        with self.engine.connect() as conn:
            return conn.execute(_NOW).scalar_one()

    def stale(
        self, system_schema: str, app_version: str, *, stale_after: timedelta, exclude: str = ""
    ) -> list[str]:
        """Executor ids silent for longer than `stale_after`. Unlocked: `claim` decides."""
        params = {"s": system_schema, "v": app_version, "stale": stale_after, "exclude": exclude}
        with self.engine.connect() as conn:
            return list(conn.execute(_STALE, params).scalars())

    @contextmanager
    def claim(
        self, system_schema: str, app_version: str, executor_id: str, *, stale_after: timedelta
    ) -> Iterator[ExecutorClaim | None]:
        """Lock the executor's row for the block if it is still silent and nobody else holds it, else
        None. Committed when the block ends, rolled back when it raises."""
        key = {"s": system_schema, "v": app_version, "e": executor_id}
        with self.engine.begin() as conn:
            silent_for = conn.execute(_CLAIM, {**key, "stale": stale_after}).scalar()
            yield None if silent_for is None else ExecutorClaim(conn, key, silent_for)


__all__ = ["ExecutorClaim", "ExecutorStore", "WorkerExecutorModel"]
