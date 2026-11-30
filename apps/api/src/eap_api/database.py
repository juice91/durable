"""Database configuration and utilities."""

import os
from typing import Generator

from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

from eap_api.deps import get_session  # noqa: F401  (re-exported; the provider lives in eap_api.deps)
from eap_run_store.pools import PoolSettings, app_engine

POOL_ENV_PREFIX = "EAP_API_DB"
# Of one API process (docs/configuration.md, "Database connections").
DEFAULT_POOL = PoolSettings(pool_size=5, max_overflow=10, pool_timeout=30.0)


def database_url_from_env() -> str:
    """EAP_DATABASE_URL: the eap_app Postgres database (required; there is no SQLite fallback)."""
    url = os.environ.get("EAP_DATABASE_URL")
    if not url:
        raise RuntimeError(
            "EAP_DATABASE_URL is not set; the API needs the eap_app Postgres database, e.g. "
            "EAP_DATABASE_URL=postgresql+psycopg://eap_app:eap_app_password@localhost:54329/eap_app"
        )
    return url


def get_engine(database_url: str | None = None):
    """The engine of the API's requests (Postgres only: JSONB columns, runs and LISTEN/NOTIFY need it): a pool of
    `EAP_API_DB_*`, through `EAP_DATABASE_POOLER` when set (`eap_run_store.pools`). What needs a session of its own
    (LISTEN, the limiter's pool) takes `database_url`, not this engine's URL."""
    url = database_url if database_url is not None else database_url_from_env()
    dialect = make_url(url).get_backend_name()
    if dialect != "postgresql":
        raise RuntimeError(f"EAP_DATABASE_URL must point at Postgres, got a {dialect!r} URL")
    return app_engine(url, POOL_ENV_PREFIX, DEFAULT_POOL)


def listen_conninfo(database_url: str) -> str:
    """The libpq connection string of the LISTEN connection, which needs a server session of its own: the database URL
    itself, never the pooler."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


def get_db(engine: Engine) -> Generator[Session, None, None]:
    """Dependency for FastAPI routes to get a database session."""
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()

