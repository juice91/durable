"""Connection pool settings, and the routing of the application database through a transaction pooler.

Every engine the platform makes has an explicit pool, read from environment variables, so that the number of
connections a deployment can open is known (docs/configuration.md, "Database connections").

`EAP_DATABASE_POOLER` (`host:port`) puts PgBouncer, in transaction mode, in front of the application database for the
ordinary queries of the API and the worker: `app_engine` connects there, with the same credentials and database name,
and without psycopg's server-side prepared statements. Whatever needs one server session keeps the address of the URL
and so goes to Postgres directly: LISTEN, session-level `SET` (the limiter's and the worker heartbeat's statement
timeouts), the DBOS system database and migrations. Code that runs on a pooled engine must therefore keep every setting
and every lock inside one transaction (`SET LOCAL`, `set_config(..., true)`, `pg_advisory_xact_lock`)."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

POOLER_ENV = "EAP_DATABASE_POOLER"
MAX_POOL = 1000

_HOST_PORT = re.compile(r"(?P<host>[A-Za-z0-9._-]+):(?P<port>[0-9]{1,5})")


class PoolSettingsError(ValueError):
    """A pool variable that cannot be used. It names the variable, never a database URL or password."""


def _whole(env: Mapping[str, str], name: str, default: int, lowest: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = None
    if value is None or not lowest <= value <= MAX_POOL:
        raise PoolSettingsError(f"{name} must be a whole number from {lowest} to {MAX_POOL}, not {raw!r}")
    return value


def pool_size_from_env(name: str, default: int, environ: Mapping[str, str] | None = None) -> int:
    """One pool size (at least 1: SQLAlchemy reads 0 as unlimited), for pools that have no other setting."""
    return _whole(os.environ if environ is None else environ, name, default, 1)


@dataclass(frozen=True)
class PoolSettings:
    """A pool of `pool_size` connections kept open, `max_overflow` more under load, and how long a checkout waits
    for one."""

    pool_size: int
    max_overflow: int
    pool_timeout: float

    @classmethod
    def from_env(
        cls, prefix: str, default: PoolSettings, environ: Mapping[str, str] | None = None
    ) -> PoolSettings:
        """`<prefix>_POOL_SIZE`, `<prefix>_MAX_OVERFLOW` and `<prefix>_POOL_TIMEOUT_SECONDS`, each over its default."""
        env = os.environ if environ is None else environ
        name = f"{prefix}_POOL_TIMEOUT_SECONDS"
        raw = (env.get(name) or "").strip()
        timeout = default.pool_timeout
        if raw:
            try:
                timeout = float(raw)
            except ValueError:
                timeout = math.nan
            if not (math.isfinite(timeout) and timeout > 0):
                raise PoolSettingsError(f"{name} must be a positive number of seconds, not {raw!r}")
        return cls(
            pool_size=_whole(env, f"{prefix}_POOL_SIZE", default.pool_size, 1),
            max_overflow=_whole(env, f"{prefix}_MAX_OVERFLOW", default.max_overflow, 0),
            pool_timeout=timeout,
        )


def pooler_from_env(environ: Mapping[str, str] | None = None) -> tuple[str, int] | None:
    """`EAP_DATABASE_POOLER` as (host, port); None when unset."""
    env = os.environ if environ is None else environ
    raw = (env.get(POOLER_ENV) or "").strip()
    if not raw:
        return None
    match = _HOST_PORT.fullmatch(raw)
    if match is None or not 1 <= int(match["port"]) <= 65535:
        # Not echoed: someone may have put a whole database URL, password included, here.
        raise PoolSettingsError(f"{POOLER_ENV} must be host:port (for example pgbouncer:6432)")
    return match["host"], int(match["port"])


def configured_engine(url: object, settings: PoolSettings, **kwargs: object) -> Engine:
    """`create_engine` with an explicit pool that checks a connection before handing it out."""
    return create_engine(
        url, pool_size=settings.pool_size, max_overflow=settings.max_overflow,
        pool_timeout=settings.pool_timeout, pool_pre_ping=True, **kwargs,
    )


def app_engine(
    url: str, prefix: str, default: PoolSettings, environ: Mapping[str, str] | None = None
) -> Engine:
    """An engine for ordinary queries on the application database: its pool from `<prefix>_*`, through the pooler when
    `EAP_DATABASE_POOLER` is set. `engine.url` is then the pooler's: a caller that needs a session of its own keeps
    the URL it passed in."""
    env = os.environ if environ is None else environ
    settings = PoolSettings.from_env(prefix, default, env)
    pooler = pooler_from_env(env)
    if pooler is None:
        return configured_engine(url, settings)
    parsed = make_url(url)
    if "options" in parsed.query:
        raise PoolSettingsError(
            f"{POOLER_ENV} is set, but the database URL carries startup `options`, which the pooler refuses"
        )
    # A prepared statement lives in one server session; in transaction mode the next transaction may get another.
    return configured_engine(
        parsed.set(host=pooler[0], port=pooler[1]), settings, connect_args={"prepare_threshold": None}
    )
