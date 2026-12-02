"""`http.request_unsafe` in the API: absent while EAP_HTTP_UNSAFE_ALLOW_HOSTS is empty (catalog, architect options,
publish), offered and marked unsafe when hosts are listed; the start-up warning."""

from __future__ import annotations

import logging

from eap_api.app import create_app

from .run_helpers import PG_URL, requires_pg

ENV = "EAP_HTTP_UNSAFE_ALLOW_HOSTS"
ID = "http.request_unsafe"
INPUT = {"method": "GET", "url": "http://erp.test.svc/x"}


def _ids(client, headers, path: str) -> set[str]:
    response = client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    return {t["id"] for t in (body["tools"] if isinstance(body, dict) else body)}


def test_without_hosts_it_does_not_exist(client, auth_header, monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    for path in ("/api/v1/tools", "/api/v1/architect/options"):
        ids = _ids(client, auth_header, path)
        assert "http.request" in ids and ID not in ids
    assert client.get(f"/api/v1/tools/{ID}", headers=auth_header).status_code == 404
    run = client.post(f"/api/v1/tools/{ID}/runs", headers=auth_header, json={"input": INPUT})
    assert run.status_code == 404, run.text


def test_with_hosts_it_is_offered_as_unsafe(client, auth_header, monkeypatch):
    monkeypatch.setenv(ENV, "erp.test.svc")
    monkeypatch.delenv("EAP_ALLOWED_TOOLS", raising=False)
    tool = client.get(f"/api/v1/tools/{ID}", headers=auth_header).json()
    assert tool["allowed"] is True and "unsafe" in tool["title"] and tool["side_effect"] is True
    assert ID in _ids(client, auth_header, "/api/v1/tools")
    options = client.get("/api/v1/architect/options", headers=auth_header).json()
    (offered,) = [t for t in options["tools"] if t["id"] == ID]
    assert offered["requires_approval"] is True and offered["category"] == "unsafe" and offered["usable_in"] == "both"


@requires_pg
def test_startup_warns_once_and_still_starts(monkeypatch, caplog):
    monkeypatch.setenv(ENV, "erp.test.svc:8069")
    with caplog.at_level(logging.WARNING, "eap_secrets.outbound"):
        app = create_app(database_url=PG_URL)
    app.state.database_engine.dispose()
    (message,) = [r.getMessage() for r in caplog.records if ENV in r.getMessage()]
    assert "erp.test.svc:8069" in message and "plaintext" in message
