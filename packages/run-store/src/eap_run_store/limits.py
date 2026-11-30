"""Rate buckets and concurrency leases shared by every API process (`rate_limit_buckets`, `concurrency_leases`,
migration 0046).

Platform state, not tenant data: a key is a digest the caller makes (it carries the tenant where the limit is a
tenant's), and a global cap spans tenants by definition. Every time is the database's clock, so the processes'
own clocks do not matter. Each check is one statement in its own transaction (autocommit), so no lock outlives it."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, Index, PrimaryKeyConstraint, String, Uuid, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Mapped, mapped_column

from eap_run_store.pools import PoolSettings, configured_engine
from eap_run_store.store import Base

STATEMENT_TIMEOUT_MS = 2_000  # a check that cannot be answered quickly is answered by the caller's fail policy
POOL_TIMEOUT_SECONDS = 2
POOL_ENV_PREFIX = "EAP_LIMITS_DB"
DEFAULT_POOL = PoolSettings(pool_size=2, max_overflow=3, pool_timeout=POOL_TIMEOUT_SECONDS)
CONNECT_TIMEOUT_SECONDS = 2


class RateLimitBucketModel(Base):
    __tablename__ = "rate_limit_buckets"

    scope: Mapped[str] = mapped_column(String, nullable=False)
    key_hash: Mapped[str] = mapped_column(String, nullable=False)
    tokens: Mapped[float] = mapped_column(Float, nullable=False)
    allowed: Mapped[bool] = mapped_column(Boolean, nullable=False)  # the last take's answer (the statement returns it)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))

    __table_args__ = (
        PrimaryKeyConstraint("scope", "key_hash", name="pk_rate_limit_buckets"),
        Index("ix_rate_limit_buckets_updated_at", "updated_at"),
        {"prefixes": ["UNLOGGED"]},
    )


class ConcurrencyLeaseModel(Base):
    __tablename__ = "concurrency_leases"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    key_hash: Mapped[str] = mapped_column(String, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_concurrency_leases"),
        Index("ix_concurrency_leases_scope", "scope", "key_hash"),
        {"prefixes": ["UNLOGGED"]},
    )


def limiter_engine(url: str) -> Engine:
    """A small pool of its own for the limiters: a busy request pool must not starve the lease heartbeat, and a
    slow database must not hold a request for the pool's default 30 s. `url` is Postgres itself, never the pooler
    (`eap_run_store.pools`): the statement timeout below is a setting of the session."""
    engine = configured_engine(
        url, PoolSettings.from_env(POOL_ENV_PREFIX, DEFAULT_POOL), isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )

    @event.listens_for(engine, "connect")
    def _bound_statements(dbapi_connection, _record) -> None:  # noqa: ANN001
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
        dbapi_connection.commit()

    return engine


# The bucket holds `capacity` tokens and gains capacity/60 per second. The SET expressions read the row as the last
# writer left it (the upsert waits for the row lock), so concurrent takes cannot both spend the last token.
_REFILLED = (
    "LEAST(CAST(:capacity AS double precision), b.tokens + GREATEST(0, EXTRACT(EPOCH FROM"
    " (statement_timestamp() - b.updated_at))) * CAST(:capacity AS double precision) / 60.0)"
)
_TAKE = text(
    "INSERT INTO rate_limit_buckets AS b (scope, key_hash, tokens, allowed, updated_at)"
    " VALUES (:scope, :key, CAST(:capacity AS double precision) - 1, true, statement_timestamp())"
    " ON CONFLICT (scope, key_hash) DO UPDATE SET"
    f" tokens = {_REFILLED} - CASE WHEN {_REFILLED} >= 1 THEN 1 ELSE 0 END,"
    f" allowed = {_REFILLED} >= 1,"
    " updated_at = GREATEST(b.updated_at, statement_timestamp())"
    " RETURNING allowed, tokens"
)
_PRUNE = text("DELETE FROM rate_limit_buckets WHERE updated_at < statement_timestamp() - make_interval(secs => :idle)")


class RateBucketStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def take(self, scope: str, key_hash: str, per_minute: int) -> float | None:
        """One token of the bucket (`per_minute` is also its size, at least 1): None when taken, else the seconds
        until there is one."""
        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            allowed, tokens = conn.execute(_TAKE, {"scope": scope, "key": key_hash, "capacity": per_minute}).one()
        return None if allowed else (1.0 - tokens) * 60.0 / per_minute

    def prune(self, idle_seconds: float) -> int:
        """Drop the buckets idle longer than `idle_seconds`. A bucket is full again after 60 s idle, so dropping
        one idle longer than that changes no answer."""
        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            return conn.execute(_PRUNE, {"idle": idle_seconds}).rowcount


@dataclass(frozen=True)
class Lease:
    """One concurrency slot: `scope` is the limiter, `key_hash` whose share of it this is."""

    id: uuid.UUID
    scope: str
    key_hash: str


_ACQUIRE = text(
    "SELECT eap_acquire_lease(:id, :scope, :key, :max_global, :max_key, CAST(:ttl AS double precision))"
)
_RENEW = text(
    "INSERT INTO concurrency_leases (id, scope, key_hash, expires_at)"
    " SELECT h.id, h.scope, h.key_hash, clock_timestamp() + make_interval(secs => :ttl)"
    " FROM unnest(CAST(:ids AS uuid[]), CAST(:scopes AS text[]), CAST(:keys AS text[])) AS h(id, scope, key_hash)"
    " ON CONFLICT (id) DO UPDATE SET expires_at = excluded.expires_at"
)
_RELEASE = text("DELETE FROM concurrency_leases WHERE id = ANY(CAST(:ids AS uuid[]))")


class ConcurrencyLeaseStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def acquire(self, lease: Lease, *, max_global: int, max_per_key: int, ttl_seconds: float) -> bool:
        """Take the slot if the limiter and the key both have room; expired leases do not count."""
        params = {
            "id": lease.id, "scope": lease.scope, "key": lease.key_hash, "max_global": max_global,
            "max_key": max_per_key, "ttl": ttl_seconds,
        }
        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            return bool(conn.execute(_ACQUIRE, params).scalar_one())

    def renew(self, leases: Sequence[Lease], *, ttl_seconds: float) -> None:
        """Move each lease's expiry to now + `ttl_seconds`. A lease that is gone (expired while the process could
        not reach the database) is put back: its slot is still in use, so it must be counted."""
        if not leases:
            return
        params = {
            "ids": [str(h.id) for h in leases], "scopes": [h.scope for h in leases],
            "keys": [h.key_hash for h in leases], "ttl": ttl_seconds,
        }
        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(_RENEW, params)

    def release(self, ids: Sequence[uuid.UUID]) -> None:
        if not ids:
            return
        with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(_RELEASE, {"ids": [str(i) for i in ids]})


__all__ = [
    "ConcurrencyLeaseModel", "ConcurrencyLeaseStore", "Lease", "RateBucketStore", "RateLimitBucketModel",
    "limiter_engine",
]
