"""The API reads settings through the registry (eap_schemas.settings), with the worker's rules. No database."""

from __future__ import annotations

import pytest

from eap_schemas import settings
from eap_schemas.settings import SettingError, SettingsError

from eap_api.app import create_app
from eap_api.external_settings import ExternalSettings
from eap_api.services import knowledge

URL = "postgresql+psycopg://eap_app:fake-password@127.0.0.1:1/eap_app"


def _clear(monkeypatch) -> None:
    for name in settings.names():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EAP_AUTH_MODE", "dev")


@pytest.mark.parametrize("name", [s.name for s in settings.SETTINGS if "api" in s.processes and s.kind != "str"])
def test_every_typed_api_setting_is_checked_at_start(monkeypatch, name) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv(name, "sk-fake-not-a-value")
    with pytest.raises((ValueError, RuntimeError), match=name):
        create_app(database_url=URL)


@pytest.mark.parametrize("name,value", [
    ("EAP_WORKFLOW_MAX_RUN_SECONDS", "never"),  # was silently 14 days here, and any integer in the worker
    ("EAP_EXTERNAL_MAX_RUNS_PER_DAY", "-1"),  # was silently the default
    ("EAP_EXECUTOR_STALE_SECONDS", "never"),  # the worker's; the API does not read it
])
def test_external_settings_are_not_silently_defaulted(monkeypatch, name, value) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv(name, value)
    if "api" not in settings.declared(name).processes:
        settings.validate("api")
        return
    with pytest.raises(SettingError, match=name):
        ExternalSettings.from_env()
    with pytest.raises(SettingsError, match=name):
        settings.validate("api")


@pytest.mark.parametrize("name,read", [
    ("EAP_KB_MAX_DOCUMENT_BYTES", knowledge.max_document_bytes),
    ("EAP_KB_MAX_INGEST_TOKENS", knowledge.max_ingest_tokens),
])
@pytest.mark.parametrize("value", ["0", "1_000", "+5", "many"])
def test_the_knowledge_caps_have_the_worker_rule(monkeypatch, name, read, value) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(SettingError, match=name):
        read()


def test_the_declared_defaults_are_the_apis_own() -> None:
    from eap_api import database, external_settings as ext, inbound_guard, launcher, otlp_limits
    from eap_run_store import limits

    expected = {
        "EAP_API_DB_POOL_SIZE": database.DEFAULT_POOL.pool_size,
        "EAP_API_DB_MAX_OVERFLOW": database.DEFAULT_POOL.max_overflow,
        "EAP_API_DB_POOL_TIMEOUT_SECONDS": database.DEFAULT_POOL.pool_timeout,
        "EAP_LIMITS_DB_POOL_SIZE": limits.DEFAULT_POOL.pool_size,
        "EAP_LIMITS_DB_MAX_OVERFLOW": limits.DEFAULT_POOL.max_overflow,
        "EAP_LIMITS_DB_POOL_TIMEOUT_SECONDS": limits.DEFAULT_POOL.pool_timeout,
        "EAP_API_DBOS_POOL_SIZE": launcher.DEFAULT_DBOS_POOL_SIZE,
        "EAP_WEBHOOK_IP_RATE_PER_MINUTE": inbound_guard.DEFAULT_IP_RATE_PER_MINUTE,
        "EAP_OTLP_RATE_LIMIT_PER_MINUTE": otlp_limits.DEFAULT_RATE_PER_MINUTE,
        "EAP_EXTERNAL_MAX_ACTIVE_RUNS_PER_CLIENT": ext.DEFAULT_CLIENT_ACTIVE,
        "EAP_EXTERNAL_MAX_ACTIVE_RUNS_PER_TENANT": ext.DEFAULT_TENANT_ACTIVE,
        "EAP_EXTERNAL_MAX_RUNS_PER_DAY": ext.DEFAULT_CLIENT_PER_DAY,
        "EAP_WORKFLOW_MAX_RUN_SECONDS": ext.DEFAULT_MAX_RUN_SECONDS,
        "EAP_EXTERNAL_REQUESTS_PER_KEY_PER_MINUTE": ext.DEFAULT_KEY_RATE,
        "EAP_EXTERNAL_IP_RATE_PER_MINUTE": ext.DEFAULT_IP_RATE,
        "EAP_EXTERNAL_CARD_REQUESTS_PER_IP_PER_MINUTE": ext.DEFAULT_CARD_RATE,
        "EAP_EXTERNAL_MAX_CONCURRENT_PER_KEY": ext.DEFAULT_KEY_CONCURRENT,
        "EAP_EXTERNAL_MAX_CONCURRENT_GLOBAL": ext.DEFAULT_CONCURRENT,
    }
    assert {name: settings.default(name) for name in expected} == expected
