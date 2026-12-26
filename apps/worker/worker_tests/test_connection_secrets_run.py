"""A connection's secret at run time (docs/secrets.md): a step that names it directly sends it as before, and a grant
on the connection is no grant on the secret."""

from __future__ import annotations

import json

import httpx2
import pytest
from eap_iam.testing import FakeGrantEngine
from eap_run_store.kb_sources import ConnectionStore
from eap_run_store.secrets import SecretStore
from eap_secrets import load_keyring
from sqlalchemy import text

from eap_worker import grants, http_tool
from worker_tests.conftest import APP_VERSION, event_rows, wait_terminal
from worker_tests.test_agent_grants import _denials, _grant, _http_spec, _post
from worker_tests.workflow_run_helpers import cleanup_definitions, enqueue_workflow_run, publish_agent, publish_workflow

FAKE = "fake-not-a-real-credential-0001"


@pytest.fixture(autouse=True)
def _keyring(mcp_env):
    return mcp_env


@pytest.fixture
def stored(worker, tenant):
    """`crm_token`, stored; yields the function that makes connection `crm` naming it."""
    SecretStore(worker.engine, load_keyring()).put(tenant, "crm_token", FAKE, "test")

    def connect() -> str:
        return ConnectionStore(worker.engine).create(
            tenant, name="crm", kind="api_token", base_url=None, config={},
            credential_refs={"token": "secret:crm_token"}, service="custom",
        ).id

    yield connect
    with worker.engine.begin() as conn:
        for table in ("settings_connections", "tenant_secrets"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant})
    cleanup_definitions(worker.engine, tenant)


def test_a_workflow_that_names_a_connections_secret_publishes_and_runs(worker, client, tenant, stored, monkeypatch):
    sent: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.headers["authorization"])
        return httpx2.Response(200, json={})

    monkeypatch.setattr(http_tool, "new_client", lambda policy, t: httpx2.AsyncClient(transport=httpx2.MockTransport(answer)))
    spec = {
        "name": "Post", "input_schema": {"type": "object"}, "start": "post",
        "steps": [{"id": "post", "type": "tool", "tool_id": "http.request", "input": {
            "method": "POST", "url": "https://hooks.example.com/x", "headers": {"Authorization": "Bearer secret:crm_token"}}}],
    }
    workflow_id, version_id = publish_workflow(worker.engine, tenant, spec)

    def run() -> None:
        run_id = enqueue_workflow_run(
            client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id, version_id=version_id,
            input_value={}, app_version=APP_VERSION,
        )
        done = wait_terminal(worker.run_store, tenant, run_id)
        assert done["status"] == "completed", done["error"]
        assert FAKE not in json.dumps([list(map(str, row)) for row in event_rows(worker.engine, run_id)])

    run()
    stored()
    run()
    assert sent == [f"Bearer {FAKE}"] * 2


def test_an_agent_granted_only_the_connection_is_refused_the_secret(worker, client, tenant, stored, monkeypatch):
    engine = FakeGrantEngine()
    grants.set_policy_engine(engine)
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    monkeypatch.setattr(http_tool, "new_client", lambda *a, **k: pytest.fail("nothing may be sent"))
    try:
        connection = stored()
        spec = _http_spec()
        agent_id = publish_agent(worker.engine, tenant, spec)
        _grant(engine, "agent", agent_id, "connection", connection)
        run_id = _post(worker, client, tenant, agent_id, spec)
        run = wait_terminal(worker.run_store, tenant, run_id)
        assert run["status"] == "completed", run["error"]
        assert grants.denial_for_connection(tenant, run_id, connection, "crm") is None  # the connection is granted
        ((_key, data),) = _denials(worker, run_id)
        assert data["message"] == "agent Poster is not authorized to use secret crm_token"
    finally:
        grants.set_policy_engine(None)
