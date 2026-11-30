"""Stored-secret references in an MCP server's header values, on the API's connection test and direct tool run:
opened as the worker opens them (the whole value, or `Bearer secret:<name>`), and never returned.
All values are obviously fake."""

from __future__ import annotations

import pytest

from .run_helpers import hard_timeout
from .test_mcp_servers import (  # noqa: F401 - fixtures
    BASE,
    app_client,
    dev_allow_loopback,
    register,
    secrets_key,
    tenant_headers,
)
from .test_mcp_tool_runs import ToolServer, runs_url

pytestmark = pytest.mark.usefixtures("secrets_key")

TOKEN = "fake-header-token-4c81d9"


@pytest.mark.parametrize(
    ("header", "stored"), [("secret:mcp_token", f"Bearer {TOKEN}"), ("Bearer secret:mcp_token", TOKEN)],
    ids=["whole", "embedded"],
)
def test_a_direct_tool_run_sends_the_stored_secret(app_client, tenant_headers, dev_allow_loopback, header, stored):
    client, _ = app_client
    _, h = tenant_headers()
    assert client.put("/api/v1/secrets/mcp_token", json={"value": stored}, headers=h).status_code == 200
    with hard_timeout(60), ToolServer(required_auth=f"Bearer {TOKEN}") as mcp:
        server = register(client, h, url=mcp.url, headers={"Authorization": header}).json()
        tested = client.post(f"{BASE}/{server['id']}/test", headers=h)
        assert tested.json()["status"] == "ok", tested.text
        r = client.post(runs_url(server["id"], "leak"), json={"input": {}}, headers=h)
        assert r.status_code == 200 and r.json()["status"] == "completed", r.text
    run = client.get(f"/api/v1/runs/{r.json()['run_id']}", headers=h)
    events = client.get(f"/api/v1/runs/{r.json()['run_id']}/events", headers=h)
    # the server echoed what it received: the secret, scrubbed, so the reference was opened and nothing returns it
    assert "REDACTED" in run.json()["output"], run.text
    assert TOKEN not in run.text + events.text + tested.text


def test_a_reference_without_a_stored_secret_is_a_stable_error(app_client, tenant_headers, dev_allow_loopback):
    client, _ = app_client
    _, h = tenant_headers()
    with hard_timeout(60), ToolServer() as mcp:
        server = register(client, h, url=mcp.url, headers={"Authorization": "secret:absent"}).json()
        tested = client.post(f"{BASE}/{server['id']}/test", headers=h)
        r = client.post(runs_url(server["id"], "add"), json={"input": {"a": 1}}, headers=h)
        assert mcp.calls == 0
    assert tested.json()["status"] == "error" and tested.json()["error_code"] == "secret_not_found", tested.text
    assert r.json()["status"] == "failed", r.text
    assert "secret_not_found" in client.get(f"/api/v1/runs/{r.json()['run_id']}", headers=h).json()["error"]
