"""The worker's start-up check warns about a non-empty EAP_MCP_DEV_ALLOW_HOSTS and still starts."""

import logging

import pytest

from eap_worker.app import validate_startup
from eap_worker.config import WorkerSettings


@pytest.mark.parametrize("mode, production", [("dev", False), ("production", True)])
def test_startup_warns_once_about_the_dev_allowlist(monkeypatch, caplog, mode, production):
    monkeypatch.setenv("EAP_DATABASE_URL", "postgresql+psycopg://u@127.0.0.1:1/none")  # never connected to
    monkeypatch.setenv("EAP_AUTH_MODE", mode)
    monkeypatch.setenv("EAP_MCP_DEV_ALLOW_HOSTS", "odoo.dev.example")
    with caplog.at_level(logging.WARNING, "eap_secrets.outbound"):
        validate_startup(WorkerSettings.from_env())  # does not refuse
    (message,) = [r.getMessage() for r in caplog.records if "EAP_MCP_DEV_ALLOW_HOSTS" in r.getMessage()]
    assert "odoo.dev.example" in message and ("EAP_AUTH_MODE=production" in message) is production
