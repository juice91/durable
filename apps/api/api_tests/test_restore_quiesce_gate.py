"""While a restore is quiesced the API answers reads and refuses changes."""

from __future__ import annotations

import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from eap_api.app import create_app
from eap_api.services.restore_quiesce import RestoreGate
from eap_run_store import RestoreQuiesceStore


@pytest.fixture
def quiesce(client, monkeypatch):
    monkeypatch.setattr(RestoreGate, "TTL_SECONDS", 0.0)
    engine = client.app.state.database_engine
    yield RestoreQuiesceStore(engine)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM restore_quiesce"))


def test_changes_are_refused_and_reads_answer(client, quiesce, auth_header):
    quiesce.begin()

    for method, path in (
        ("post", "/api/v1/agents"),
        ("put", f"/api/v1/workflows/{uuid.uuid4()}"),
        ("delete", f"/api/v1/agents/{uuid.uuid4()}"),
        ("patch", f"/api/v1/agents/{uuid.uuid4()}"),
    ):
        response = getattr(client, method)(path, headers=auth_header)
        assert response.status_code == 503, (method, path, response.text)
        assert response.json()["code"] == "restore_quiesced"
        assert int(response.headers["retry-after"]) > 0

    assert client.get("/api/v1/agents", headers=auth_header).status_code == 200
    assert client.get("/healthz").status_code == 200


def test_webhooks_and_the_external_doors_are_refused_too(client, quiesce):
    quiesce.begin()
    for path in (f"/api/v1/hooks/{uuid.uuid4()}", "/api/v1/external/mcp", "/api/v1/mcp", "/api/v1/ag-ui/run"):
        response = client.post(path, json={})
        assert response.status_code == 503, (path, response.status_code, response.text)


def test_a_person_can_still_sign_in_and_out(client, quiesce):
    quiesce.begin()
    for path in ("/api/v1/local-auth/sign-in", "/api/v1/local-auth/refresh", "/api/v1/local-auth/sign-out"):
        assert client.post(path, json={}).status_code != 503, path


def test_a_release_opens_the_api_without_a_restart(client, quiesce, auth_header):
    quiesce.begin()
    assert client.post("/api/v1/agents", json={}, headers=auth_header).status_code == 503

    quiesce.release(lambda cron, zone, now: now)

    assert client.post("/api/v1/agents", json={}, headers=auth_header).status_code == 422


def test_a_quiesced_start_writes_nothing(client, quiesce, monkeypatch):
    from eap_api.services import architect

    from .run_helpers import PG_URL

    reconciled = []
    monkeypatch.setattr(architect, "reconcile_all_seeds", lambda engine: reconciled.append(engine))
    quiesce.begin()
    app = create_app(database_url=PG_URL)
    with TestClient(app):
        pass
    app.state.database_engine.dispose()

    assert reconciled == []


class _Store:
    def __init__(self) -> None:
        self.calls, self.row = 0, {"id": 1}

    def active(self):
        self.calls += 1
        return self.row


def test_the_gate_asks_the_database_at_most_once_per_ttl():
    store, now = _Store(), [100.0]
    gate = RestoreGate(store, clock=lambda: now[0])
    assert [gate.quiesced(), gate.quiesced()] == [True, True]
    assert store.calls == 1
    store.row, now[0] = None, now[0] + RestoreGate.TTL_SECONDS + 0.1
    assert gate.quiesced() is False
    assert store.calls == 2


def test_a_change_is_refused_when_the_database_cannot_say_whether_it_is_quiesced(client, monkeypatch, auth_header):
    # A transient database error never lets a change through: the request fails and nothing is written.
    monkeypatch.setattr(RestoreGate, "TTL_SECONDS", 0.0)
    before = client.get("/api/v1/agents", headers=auth_header).json()

    def unreachable(self):
        raise OperationalError("SELECT", {}, psycopg.OperationalError("connection refused"))

    monkeypatch.setattr(RestoreQuiesceStore, "active", unreachable)
    failing = TestClient(client.app, raise_server_exceptions=False)
    spec = {"spec": {"name": "A", "model": {"provider": "openai", "name": "gpt-4"}}}
    assert failing.post("/api/v1/agents", json=spec, headers=auth_header).status_code == 500
    assert client.get("/api/v1/agents", headers=auth_header).json() == before


def test_the_gate_asks_again_after_a_failed_read():
    store, now = _Store(), [100.0]
    gate = RestoreGate(store, clock=lambda: now[0])
    assert gate.quiesced() is True
    answers, now[0] = [OSError("gone"), None], now[0] + RestoreGate.TTL_SECONDS + 0.1

    def flaky():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    store.active = flaky
    with pytest.raises(OSError):
        gate.quiesced()
    assert gate.quiesced() is False
