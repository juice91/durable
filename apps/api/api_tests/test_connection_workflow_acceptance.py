"""A service connection from end to end: set up through the API, used by a published workflow, run by a real
`python -m eap_worker` subprocess (the guide is `docs/connections.md`).

The worker's HTTP client is replaced by a mock transport that plays the service (`new_client` of
`eap_worker.http_tool`, registered by a tiny launcher): no request leaves the machine. The mock writes what it
received to a file, and answers with the `Authorization` header it got, as a careless service might.

- a step with `connection` and `path` sends the stored token, and the run's records hold the connection's name
  and never the token;
- a disabled connection fails the next run with `connection_disabled` and nothing is sent;
- the connection's secret stays an ordinary secret: a step may still name it as `secret:<name>`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from eap_api.app import create_app
from eap_db.testing import delete_tenant_rows
from eap_secrets import KEY_ENV, generate_key

from .conftest import get_auth_header
from .run_helpers import PG_URL, cleanup_tenant, requires_pg
from .test_run_e2e import DBOS_URL, REPO_ROOT, _drop_schema

API = "/api/v1"
TERMINAL = ("completed", "failed", "needs_attention", "cancelled")
CONNECTION = "crm"
SECRET = "crm-token"
TOKEN = "FAKE-crm-token-not-real-5820"  # obviously fake
BASE_URL = "https://api.example.com"

# The worker's entry point with `http.request` talking to a mock service (see the module docstring).
WORKER_LAUNCHER = """
import json, os, runpy
import httpx2
import eap_worker.http_tool as http_tool

LOG = os.environ["EAP_TEST_SERVICE_LOG"]


def handler(request):
    with open(LOG, "a") as f:
        f.write(json.dumps({"method": request.method, "url": str(request.url),
                            "auth": request.headers.get("authorization")}) + "\\n")
    return httpx2.Response(200, json={"seen": request.headers.get("authorization")})


http_tool.new_client = lambda policy, timeout_s: httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
runpy.run_module("eap_worker", run_name="__main__")
"""


def one_step(name: str, **input_: Any) -> dict[str, Any]:
    return {"name": name, "input_schema": {"type": "object"}, "start": "call",
            "steps": [{"id": "call", "type": "tool", "tool_id": "http.request", "input": input_}]}


class Stack:
    def __init__(self, client: TestClient, engine: Any, tenant: str, service_log: Path) -> None:
        self.client, self.engine, self.tenant, self.service_log = client, engine, tenant, service_log
        self.h = get_auth_header(tenant, "alice")

    def publish(self, spec: dict[str, Any]) -> str:
        created = self.client.post(f"{API}/workflows", json={"spec": spec}, headers=self.h)
        assert created.status_code == 201, created.text
        workflow_id = created.json()["id"]
        published = self.client.post(f"{API}/workflows/{workflow_id}/versions", headers=self.h)
        assert published.status_code == 201, published.text
        assert published.json()["warnings"] == []
        return workflow_id

    def run(self, workflow_id: str, timeout: float = 90) -> tuple[str, dict[str, Any]]:
        started = self.client.post(f"{API}/workflows/{workflow_id}/runs", json={"input": {}}, headers=self.h)
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        deadline = time.monotonic() + timeout
        while True:
            run = self.client.get(f"{API}/runs/{run_id}", headers=self.h).json()
            if run["status"] in TERMINAL:
                return run_id, run
            assert time.monotonic() < deadline, run
            time.sleep(0.25)

    def events(self, run_id: str) -> dict[str, tuple[str, dict[str, Any]]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT event_key, type, data FROM execution_events WHERE run_id = :r ORDER BY seq"), {"r": run_id})
            return {r.event_key: (r.type, r.data) for r in rows}

    def everything_recorded(self, run_id: str) -> str:
        with self.engine.connect() as conn:
            row = conn.execute(text("SELECT to_jsonb(r)::text FROM runs r WHERE id = :r"), {"r": run_id}).scalar_one()
            events = conn.execute(
                text("SELECT data::text FROM execution_events WHERE run_id = :r"), {"r": run_id}).scalars().all()
        return "\n".join([row, *events])

    def sent(self) -> list[dict[str, Any]]:
        if not self.service_log.exists():
            return []
        return [json.loads(line) for line in self.service_log.read_text().splitlines() if line]


@pytest.fixture(scope="module")
def stack() -> Iterator[Stack]:
    """The API in-process and a worker subprocess whose HTTP client is the mock service."""
    suffix = uuid.uuid4().hex[:10]
    service_log = Path(tempfile.mkdtemp()) / "service.log"
    env = {
        "EAP_DATABASE_URL": PG_URL or "",
        "EAP_DBOS_URL": DBOS_URL,
        "EAP_DBOS_SYSTEM_SCHEMA": f"eap_test_api_{suffix}",
        "EAP_APP_VERSION": f"conn-{suffix}",
        "EAP_EXECUTOR_ID": f"conn-{suffix}",
        "EAP_QUEUE_POLL_SECONDS": "0.2",
        "EAP_ALLOWED_MODELS": "test:*",
        "EAP_TEST_SERVICE_LOG": str(service_log),
        KEY_ENV: generate_key(),
    }
    log = tempfile.NamedTemporaryFile("w+", suffix=".log", delete=False)  # noqa: SIM115
    proc = subprocess.Popen([sys.executable, "-c", WORKER_LAUNCHER], cwd=REPO_ROOT, env={**os.environ, **env},
                            stdout=log, stderr=subprocess.STDOUT, text=True)
    patch = pytest.MonkeyPatch()
    engine, tenant = None, f"t{uuid.uuid4().hex[:10]}"
    try:
        deadline = time.monotonic() + 60
        while "EAP_WORKER_READY" not in Path(log.name).read_text():
            assert proc.poll() is None and time.monotonic() < deadline, Path(log.name).read_text()[-3000:]
            time.sleep(0.3)
        for k, v in env.items():
            patch.setenv(k, v)
        patch.setenv("EAP_AUTH_MODE", "dev")
        app = create_app(database_url=PG_URL)
        engine = app.state.database_engine
        with TestClient(app) as client:
            yield Stack(client, engine, tenant, service_log)
    finally:
        patch.undo()
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        if engine is not None:
            cleanup_tenant(engine, tenant)
            with engine.begin() as conn:
                delete_tenant_rows(conn, tenant, "settings_connections", "tenant_secrets", "workflow_versions",
                                   "workflows")
            engine.dispose()
        _drop_schema(env["EAP_DBOS_SYSTEM_SCHEMA"])
        log.close()
        os.unlink(log.name)


@pytest.fixture(autouse=True)
def _models_for_the_stack(monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*")


@requires_pg
def test_a_published_workflow_calls_through_a_connection_until_it_is_disabled(stack):
    stored = stack.client.put(f"{API}/secrets/{SECRET}", json={"value": TOKEN}, headers=stack.h)
    assert stored.status_code == 200, stored.text
    added = stack.client.post(f"{API}/settings/connections", headers=stack.h, json={
        "name": CONNECTION, "service": "custom", "kind": "api_token", "base_url": BASE_URL,
        "credential_refs": {"token": f"secret:{SECRET}"},
    })
    assert added.status_code == 201, added.text
    workflow_id = stack.publish(one_step("Read contacts", method="GET", connection=CONNECTION, path="/v1/contacts"))

    run_id, run = stack.run(workflow_id)
    assert run["status"] == "completed", run
    (request,) = stack.sent()
    assert request == {"method": "GET", "url": f"{BASE_URL}/v1/contacts", "auth": f"Bearer {TOKEN}"}
    recorded = stack.everything_recorded(run_id)
    assert CONNECTION in recorded and TOKEN not in recorded
    events = stack.events(run_id)
    assert events["step:call:started"][1]["input"]["connection"] == CONNECTION
    assert events["step:call:completed"][1]["output"]["json"] == {"seen": "Bearer [REDACTED]"}

    disabled = stack.client.patch(
        f"{API}/settings/connections/{added.json()['id']}", json={"enabled": False}, headers=stack.h)
    assert disabled.status_code == 200, disabled.text
    run_id, run = stack.run(workflow_id)
    assert run["status"] == "failed", run
    assert stack.events(run_id)["end"][1]["error_code"] == "connection_disabled"
    assert len(stack.sent()) == 1  # nothing was sent
    assert TOKEN not in stack.everything_recorded(run_id)

    # The secret of a connection stays an ordinary secret, also while the connection is disabled.
    direct = stack.publish(one_step("Read contacts directly", method="GET", url=f"{BASE_URL}/v1/direct",
                                    headers={"Authorization": f"Bearer secret:{SECRET}"}))
    run_id, run = stack.run(direct)
    assert run["status"] == "completed", run
    assert stack.sent()[-1] == {"method": "GET", "url": f"{BASE_URL}/v1/direct", "auth": f"Bearer {TOKEN}"}
    assert TOKEN not in stack.everything_recorded(run_id)
