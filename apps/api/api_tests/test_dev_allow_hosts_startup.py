"""The API warns at start about a non-empty EAP_MCP_DEV_ALLOW_HOSTS and still starts."""

from __future__ import annotations

import logging

from eap_api.app import create_app

from .run_helpers import PG_URL, requires_pg


@requires_pg
def test_startup_warns_once_about_the_dev_allowlist(monkeypatch, caplog):
    monkeypatch.setenv("EAP_MCP_DEV_ALLOW_HOSTS", "odoo.dev.example")
    with caplog.at_level(logging.WARNING, "eap_secrets.outbound"):
        app = create_app(database_url=PG_URL)  # does not refuse
    app.state.database_engine.dispose()
    (message,) = [r.getMessage() for r in caplog.records if "EAP_MCP_DEV_ALLOW_HOSTS" in r.getMessage()]
    assert "odoo.dev.example" in message and "private addresses" in message
