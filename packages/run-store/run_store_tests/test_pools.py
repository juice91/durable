"""Pool settings and the routing of the application engines through a transaction pooler (eap_run_store.pools).
No database: `create_engine` connects nothing until it is used."""

from __future__ import annotations

import pytest
from sqlalchemy import event

from eap_run_store.pools import (
    POOLER_ENV,
    PoolSettings,
    PoolSettingsError,
    app_engine,
    configured_engine,
    pool_size_from_env,
    pooler_from_env,
)

URL = "postgresql+psycopg://eap_app:fake-password@postgres.example:5432/eap_app"
DEFAULTS = PoolSettings(pool_size=5, max_overflow=10, pool_timeout=30.0)


def test_unset_variables_keep_the_defaults() -> None:
    assert PoolSettings.from_env("EAP_API_DB", DEFAULTS, {}) == DEFAULTS


def test_blank_variables_keep_the_defaults() -> None:
    env = {"EAP_API_DB_POOL_SIZE": " ", "EAP_API_DB_MAX_OVERFLOW": "", "EAP_API_DB_POOL_TIMEOUT_SECONDS": ""}

    assert PoolSettings.from_env("EAP_API_DB", DEFAULTS, env) == DEFAULTS


def test_each_setting_is_read_under_its_prefix() -> None:
    env = {
        "EAP_API_DB_POOL_SIZE": "7", "EAP_API_DB_MAX_OVERFLOW": "0", "EAP_API_DB_POOL_TIMEOUT_SECONDS": "2.5",
        "EAP_WORKER_DB_POOL_SIZE": "99",
    }

    assert PoolSettings.from_env("EAP_API_DB", DEFAULTS, env) == PoolSettings(7, 0, 2.5)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("EAP_API_DB_POOL_SIZE", "0"),  # SQLAlchemy reads 0 as "no limit"
        ("EAP_API_DB_POOL_SIZE", "-1"),
        ("EAP_API_DB_POOL_SIZE", "1001"),
        ("EAP_API_DB_POOL_SIZE", "five"),
        ("EAP_API_DB_POOL_SIZE", "1.5"),
        ("EAP_API_DB_MAX_OVERFLOW", "-1"),  # -1 is "unbounded" to SQLAlchemy
        ("EAP_API_DB_MAX_OVERFLOW", "1001"),
        ("EAP_API_DB_POOL_TIMEOUT_SECONDS", "0"),
        ("EAP_API_DB_POOL_TIMEOUT_SECONDS", "nan"),
        ("EAP_API_DB_POOL_TIMEOUT_SECONDS", "inf"),
        ("EAP_API_DB_POOL_TIMEOUT_SECONDS", "soon"),
    ],
)
def test_a_value_outside_the_range_is_refused_and_names_the_variable(name: str, value: str) -> None:
    with pytest.raises(PoolSettingsError, match=name):
        PoolSettings.from_env("EAP_API_DB", DEFAULTS, {name: value})


def test_a_single_pool_size_variable() -> None:
    assert pool_size_from_env("EAP_DBOS_SYS_POOL_SIZE", 20, {}) == 20
    assert pool_size_from_env("EAP_DBOS_SYS_POOL_SIZE", 20, {"EAP_DBOS_SYS_POOL_SIZE": "8"}) == 8
    with pytest.raises(PoolSettingsError, match="EAP_DBOS_SYS_POOL_SIZE"):
        pool_size_from_env("EAP_DBOS_SYS_POOL_SIZE", 20, {"EAP_DBOS_SYS_POOL_SIZE": "0"})


def test_no_pooler_by_default() -> None:
    assert pooler_from_env({}) is None
    assert pooler_from_env({POOLER_ENV: "  "}) is None


def test_the_pooler_is_host_and_port() -> None:
    assert pooler_from_env({POOLER_ENV: "pgbouncer.example.svc:6432"}) == ("pgbouncer.example.svc", 6432)


@pytest.mark.parametrize(
    "value",
    [
        "pgbouncer", ":6432", "pgbouncer:", "pgbouncer:0", "pgbouncer:65536", "pgbouncer:x",
        "postgresql://u:fake-password@pgbouncer:6432/eap_app", "user@pgbouncer:6432", "pgbouncer:6432/eap_app",
    ],
)
def test_a_pooler_that_is_not_host_and_port_is_refused_without_echoing_it(value: str) -> None:
    with pytest.raises(PoolSettingsError, match=POOLER_ENV) as refused:
        pooler_from_env({POOLER_ENV: value})

    assert "fake-password" not in str(refused.value)


def test_configured_engine_applies_the_settings_with_pre_ping() -> None:
    engine = configured_engine(URL, PoolSettings(3, 4, 7.0))

    assert (engine.pool.size(), engine.pool._max_overflow, engine.pool._timeout) == (3, 4, 7.0)
    assert engine.pool._pre_ping is True
    assert (engine.url.host, engine.url.port) == ("postgres.example", 5432)
    engine.dispose()


def _connect_params(engine) -> dict:
    """The keyword arguments the engine's pool would hand to psycopg.connect."""
    seen: dict = {}

    class Stop(Exception):
        pass

    @event.listens_for(engine, "do_connect")
    def capture(_dialect, _record, _cargs, cparams):
        seen.update(cparams)
        raise Stop

    with pytest.raises(Stop):
        engine.connect()
    return seen


def test_app_engine_without_a_pooler_connects_to_postgres_and_keeps_prepared_statements() -> None:
    engine = app_engine(URL, "EAP_API_DB", DEFAULTS, {})

    assert (engine.url.host, engine.url.port) == ("postgres.example", 5432)
    assert "prepare_threshold" not in _connect_params(engine)
    engine.dispose()


def test_app_engine_with_a_pooler_connects_to_it_without_server_side_prepared_statements() -> None:
    env = {POOLER_ENV: "pgbouncer.example:6432", "EAP_API_DB_POOL_SIZE": "2"}

    engine = app_engine(URL, "EAP_API_DB", DEFAULTS, env)

    params = _connect_params(engine)
    assert (params["host"], params["port"], params["dbname"], params["user"]) == (
        "pgbouncer.example", 6432, "eap_app", "eap_app",
    )
    assert params["password"] == "fake-password"
    assert params["prepare_threshold"] is None
    assert engine.pool.size() == 2
    engine.dispose()


def test_app_engine_refuses_startup_options_with_a_pooler() -> None:
    """PgBouncer rejects the `options` startup parameter, so a URL that carries one must fail at start, not on the
    first query."""
    with pytest.raises(PoolSettingsError, match=POOLER_ENV):
        app_engine(f"{URL}?options=-csearch_path%3Dx", "EAP_API_DB", DEFAULTS, {POOLER_ENV: "pgbouncer:6432"})
