"""Which connections of the API go through the pooler (`EAP_DATABASE_POOLER`) and which go to Postgres directly.
No database: the schema check is stubbed and no connection is opened."""

from __future__ import annotations

import pytest

import eap_db
from eap_api.app import create_app
from eap_api.database import get_engine
from eap_api.deps import close_limiters, shared_limits_of

URL = "postgresql+psycopg://eap_app:fake-password@postgres.example:5432/eap_app"
POOLER = "pgbouncer.example:6432"


@pytest.fixture
def routed_app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("EAP_DATABASE_POOLER", POOLER)
    monkeypatch.setenv("EAP_RATE_LIMIT_BACKEND", "shared")
    monkeypatch.setattr(eap_db, "require_schema_at_head", lambda _engine: None)
    app = create_app(database_url=URL)
    yield app
    close_limiters(app)
    app.state.database_engine.dispose()


def _address(url) -> tuple[str, int]:
    return url.host, url.port


def test_the_api_pool_defaults_and_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    default = get_engine(URL)
    assert (default.pool.size(), default.pool._max_overflow, default.pool._timeout) == (5, 10, 30.0)
    assert default.pool._pre_ping is True

    monkeypatch.setenv("EAP_API_DB_POOL_SIZE", "3")
    monkeypatch.setenv("EAP_API_DB_MAX_OVERFLOW", "1")
    monkeypatch.setenv("EAP_API_DB_POOL_TIMEOUT_SECONDS", "4")
    sized = get_engine(URL)
    assert (sized.pool.size(), sized.pool._max_overflow, sized.pool._timeout) == (3, 1, 4.0)


def test_ordinary_queries_go_through_the_pooler(routed_app) -> None:
    assert _address(routed_app.state.database_engine.url) == ("pgbouncer.example", 6432)


def test_the_listen_connection_goes_to_postgres(routed_app) -> None:
    conninfo = routed_app.state.delta_source.conninfo

    assert "@postgres.example:5432/eap_app" in conninfo
    assert conninfo.startswith("postgresql://eap_app:fake-password@")


def test_the_limiter_pool_goes_to_postgres(routed_app, monkeypatch: pytest.MonkeyPatch) -> None:
    from eap_api import deps

    made = []
    real = deps.limiter_engine

    def record(url):
        engine = real(url)
        made.append(engine)
        return engine

    monkeypatch.setattr(deps, "limiter_engine", record)

    assert shared_limits_of(routed_app) is not None
    assert [_address(engine.url) for engine in made] == [("postgres.example", 5432)]
