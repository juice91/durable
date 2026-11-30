"""The worker's database pools: their sizes from the environment, and which of them use the pooler
(`EAP_DATABASE_POOLER`). No database: no connection is opened."""

from __future__ import annotations

import dataclasses

import pytest

import dbos
from eap_worker import kb_source_sync, schedule_tick
from eap_worker.app import dbos_config, validate_startup
from eap_worker.config import WorkerSettings
from eap_worker.runtime import WorkerRuntime

APP = "postgresql+psycopg://eap_app:fake-password@postgres.example:5432/eap_app"
DBOS_URL = "postgresql://eap_dbos:fake-password@postgres.example:5432/eap_dbos"
VARIABLES = (
    "EAP_DATABASE_POOLER", "EAP_DBOS_SYS_POOL_SIZE", "EAP_WORKER_DBOS_CLIENT_POOL_SIZE",
    *(f"{prefix}_{name}" for prefix in ("EAP_WORKER_DB", "EAP_SCHEDULE_TICK_DB")
      for name in ("POOL_SIZE", "MAX_OVERFLOW", "POOL_TIMEOUT_SECONDS")),
)


@pytest.fixture(autouse=True)
def clean(monkeypatch: pytest.MonkeyPatch):
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(schedule_tick, "_dbos_engine", None)
    monkeypatch.setattr(kb_source_sync, "_client", None)


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> WorkerSettings:
    return dataclasses.replace(WorkerSettings.from_env(), app_database_url=APP, dbos_system_database_url=DBOS_URL)


def _pool(engine) -> tuple:
    pool = engine.pool
    return pool.size(), pool._max_overflow, pool._timeout, pool._pre_ping


def test_the_application_pool(settings, monkeypatch: pytest.MonkeyPatch) -> None:
    default = WorkerRuntime(settings).engine
    assert _pool(default) == (5, 10, 30.0, True)
    assert default.url.host == "postgres.example"

    monkeypatch.setenv("EAP_WORKER_DB_POOL_SIZE", "8")
    monkeypatch.setenv("EAP_WORKER_DB_MAX_OVERFLOW", "2")
    monkeypatch.setenv("EAP_WORKER_DB_POOL_TIMEOUT_SECONDS", "9")
    monkeypatch.setenv("EAP_DATABASE_POOLER", "pgbouncer.example:6432")
    pooled = WorkerRuntime(settings).engine
    assert _pool(pooled) == (8, 2, 9.0, True)
    assert (pooled.url.host, pooled.url.port) == ("pgbouncer.example", 6432)


def test_the_schedule_ticks_dbos_pool_goes_to_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_DATABASE_POOLER", "pgbouncer.example:6432")

    engine = schedule_tick._dbos_engine_for(DBOS_URL)

    assert _pool(engine) == (2, 2, 30.0, True)
    assert (engine.url.host, engine.url.port) == ("postgres.example", 5432)


def test_the_schedule_ticks_dbos_pool_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_SCHEDULE_TICK_DB_POOL_SIZE", "1")
    monkeypatch.setenv("EAP_SCHEDULE_TICK_DB_MAX_OVERFLOW", "0")

    assert _pool(schedule_tick._dbos_engine_for(DBOS_URL))[:2] == (1, 0)


def test_the_dbos_system_pool(settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_DATABASE_POOLER", "pgbouncer.example:6432")
    config = dbos_config(settings)
    assert config["sys_db_pool_size"] == 20
    assert config["system_database_url"] == DBOS_URL  # direct: DBOS listens and sets session settings

    monkeypatch.setenv("EAP_DBOS_SYS_POOL_SIZE", "12")
    assert dbos_config(settings)["sys_db_pool_size"] == 12


@pytest.mark.parametrize(("value", "expected"), [(None, 5), ("3", 3)])
def test_the_dbos_client_pool_of_the_source_sync(settings, monkeypatch: pytest.MonkeyPatch, value, expected) -> None:
    made: list[dict] = []
    monkeypatch.setattr(dbos, "DBOSClient", lambda **kwargs: made.append(kwargs) or object())
    monkeypatch.setattr(kb_source_sync, "get_runtime", lambda: type("Runtime", (), {"settings": settings}))
    if value is not None:
        monkeypatch.setenv("EAP_WORKER_DBOS_CLIENT_POOL_SIZE", value)

    kb_source_sync._dbos_client()

    assert made[0]["system_database_pool_size"] == expected


@pytest.mark.parametrize(
    "name",
    ["EAP_WORKER_DB_POOL_SIZE", "EAP_SCHEDULE_TICK_DB_MAX_OVERFLOW", "EAP_DBOS_SYS_POOL_SIZE",
     "EAP_WORKER_DBOS_CLIENT_POOL_SIZE", "EAP_DATABASE_POOLER"],
)
def test_a_bad_pool_setting_stops_the_start(settings, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "-1")

    with pytest.raises(ValueError, match=name):
        validate_startup(settings)
