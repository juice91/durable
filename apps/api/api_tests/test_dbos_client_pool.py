"""The size of the API's DBOS system database pool (`EAP_API_DBOS_POOL_SIZE`)."""

from __future__ import annotations

import pytest

import dbos
from eap_api.launcher import DBOSRunLauncher, LauncherSettings

SETTINGS = LauncherSettings(
    system_database_url="postgresql://eap_dbos:fake-password@postgres.example:5432/eap_dbos",
    system_schema="dbos", app_version="m1",
)


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    calls: list[dict] = []

    class Client:
        def __init__(self, **kwargs) -> None:
            calls.append(kwargs)

    monkeypatch.setattr(dbos, "DBOSClient", Client)
    return calls


def test_the_default_pool(made, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EAP_API_DBOS_POOL_SIZE", raising=False)

    DBOSRunLauncher(SETTINGS)._get_client()

    assert made[0]["system_database_pool_size"] == 5
    assert made[0]["system_database_url"] == SETTINGS.system_database_url


def test_the_pool_from_the_environment(made, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_API_DBOS_POOL_SIZE", "2")

    DBOSRunLauncher(LauncherSettings.from_env())._get_client()

    assert made[0]["system_database_pool_size"] == 2


def test_a_bad_value_fails_when_the_settings_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_API_DBOS_POOL_SIZE", "0")

    with pytest.raises(ValueError, match="EAP_API_DBOS_POOL_SIZE"):
        LauncherSettings.from_env()
