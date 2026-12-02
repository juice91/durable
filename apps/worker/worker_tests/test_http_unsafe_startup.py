"""The worker's start-up check warns about a non-empty EAP_HTTP_UNSAFE_ALLOW_HOSTS and refuses a malformed one."""

import logging

import pytest

from eap_worker.app import validate_startup
from eap_worker.config import WorkerSettings

ENV = "EAP_HTTP_UNSAFE_ALLOW_HOSTS"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("EAP_DATABASE_URL", "postgresql+psycopg://u@127.0.0.1:1/none")  # never connected to


@pytest.mark.parametrize("mode, production", [("dev", False), ("production", True)])
def test_startup_warns_once_and_still_starts(monkeypatch, caplog, mode, production):
    monkeypatch.setenv("EAP_AUTH_MODE", mode)
    monkeypatch.setenv(ENV, "erp.test.svc:8069")
    with caplog.at_level(logging.WARNING, "eap_secrets.outbound"):
        validate_startup(WorkerSettings.from_env())
    (message,) = [r.getMessage() for r in caplog.records if ENV in r.getMessage()]
    assert "erp.test.svc:8069" in message and ("EAP_AUTH_MODE=production" in message) is production


def test_a_malformed_entry_fails_the_start(monkeypatch):
    monkeypatch.setenv(ENV, "http://erp.test.svc")
    with pytest.raises(ValueError, match=ENV):
        validate_startup(WorkerSettings.from_env())
