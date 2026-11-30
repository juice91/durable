"""The API process removes query strings from every library's log records, with or without telemetry."""

from __future__ import annotations

import logging

from eap_api.app import create_app

from .run_helpers import PG_URL, requires_pg

pytestmark = requires_pg


def test_creating_the_app_installs_the_log_url_redaction(monkeypatch, caplog):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    before = logging.getLogRecordFactory()
    logging.setLogRecordFactory(logging.LogRecord)
    try:
        app = create_app(database_url=PG_URL)
        app.state.database_engine.dispose()
        caplog.set_level(logging.INFO)
        logging.getLogger("httpx2").info("HTTP Request: GET %s", "https://a.example/p?key=FAKE-value")
        assert caplog.records[-1].getMessage() == "HTTP Request: GET https://a.example/p?[REDACTED]"
    finally:
        logging.setLogRecordFactory(before)
