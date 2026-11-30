"""The limiter engine's own small pool, sized by `EAP_LIMITS_DB_*`. No database."""

from __future__ import annotations

from eap_run_store.limits import limiter_engine

URL = "postgresql+psycopg://eap_app:fake-password@postgres.example:5432/eap_app"


def test_defaults(monkeypatch) -> None:
    for name in ("EAP_LIMITS_DB_POOL_SIZE", "EAP_LIMITS_DB_MAX_OVERFLOW", "EAP_LIMITS_DB_POOL_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)

    pool = limiter_engine(URL).pool

    assert (pool.size(), pool._max_overflow, pool._timeout, pool._pre_ping) == (2, 3, 2.0, True)


def test_variables(monkeypatch) -> None:
    monkeypatch.setenv("EAP_LIMITS_DB_POOL_SIZE", "1")
    monkeypatch.setenv("EAP_LIMITS_DB_MAX_OVERFLOW", "0")
    monkeypatch.setenv("EAP_LIMITS_DB_POOL_TIMEOUT_SECONDS", "0.5")

    pool = limiter_engine(URL).pool

    assert (pool.size(), pool._max_overflow, pool._timeout) == (1, 0, 0.5)
