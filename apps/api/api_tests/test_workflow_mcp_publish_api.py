"""Publishing a workflow with an `mcp_tool` step through every publish path of the API: the server is listed live
(a real FastMCP server on 127.0.0.1), the version is pinned, and a newly used server goes through publish grants."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from eap_api.service_deps.connections import get_outbound_policy
from eap_api.services.mcp_publish import McpPublishListing
from eap_run_store.mcp_publish import ServerListing, ToolListing
from eap_schemas.mcp import mcp_tool_schema_hash

from .mcp_control_helpers import world as control_world  # noqa: F401 - fixtures
from .run_helpers import hard_timeout
from .test_agent_grants_api import world as grants_world  # noqa: F401 - fixtures
from .test_agent_grants_api import _audit, _server
from .test_agent_workflows import make_bot
from .test_architect_api import api, draft_wf  # noqa: F401 - fixtures
from .test_iam_p2b_wave1 import API
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401 - fixtures
from .test_mcp_servers import (  # noqa: F401 - fixtures
    app_client,
    dev_allow_loopback,
    register,
    secrets_key,
    tenant_headers,
)
from .test_mcp_tool_runs import ToolServer

pytestmark = pytest.mark.usefixtures("secrets_key")

WORKFLOWS = "/api/v1/workflows"


def definition(server: str, tool: str = "add", input: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": f"Mcp {uuid.uuid4().hex[:6]}",
        "input_schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
        "start": "sum",
        "steps": [{"id": "sum", "type": "mcp_tool", "server": server, "tool": tool,
                   "input": {"a": {"$ref": "input.n"}} if input is None else input}],
    }


def _create(client, h, spec) -> str:
    r = client.post(WORKFLOWS, json={"spec": spec}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _publish(client, h, wid):
    return client.post(f"{WORKFLOWS}/{wid}/versions", headers=h)


def test_publish_lists_the_server_and_pins_the_version(app_client, tenant_headers, dev_allow_loopback):
    client, _ = app_client
    _, h = tenant_headers()
    with hard_timeout(60), ToolServer() as mcp:
        server = register(client, h, url=mcp.url, name="calc").json()
        wid = _create(client, h, definition("calc"))
        done = _publish(client, h, wid)
        assert done.status_code == 201, done.text
        pin = done.json()["spec"]["steps"][0]["pin"]
        assert pin["server_id"] == server["id"] and pin["read_only"] is False and len(pin["schema_hash"]) == 64
        assert [w["code"] for w in done.json()["warnings"]] == ["mcp_side_effect_tool"]
        assert mcp.calls == 0  # publishing lists, it never calls

        by_id = _create(client, h, definition(server["id"]))
        assert _publish(client, h, by_id).status_code == 201

        # A restore lists again.
        patched = client.patch(f"{WORKFLOWS}/{wid}", json={"spec": definition("calc", input={"a": 7})}, headers=h)
        assert patched.status_code == 200, patched.text
        assert _publish(client, h, wid).status_code == 201
        restored = client.post(f"{WORKFLOWS}/{wid}/versions/1/restore", json={}, headers=h)
        assert restored.status_code == 201, restored.text
        assert restored.json()["spec"]["steps"][0]["pin"] == pin


@pytest.mark.parametrize(("spec", "message"), [
    (definition("nowhere"), "step 'sum': MCP server 'nowhere' was not found"),
    (definition("calc", tool="missing"), "step 'sum': MCP server 'calc' has no tool 'missing'"),
    (definition("calc", input={"a": "not-a-number-value"}),
     "step 'sum': input 'a' does not match the input schema of tool 'add'"),
])
def test_publish_is_refused_for_what_the_server_does_not_offer(
    app_client, tenant_headers, dev_allow_loopback, spec, message
):
    client, _ = app_client
    _, h = tenant_headers()
    with hard_timeout(60), ToolServer() as mcp:
        register(client, h, url=mcp.url, name="calc")
        wid = _create(client, h, spec)
        refused = _publish(client, h, wid)
        assert refused.status_code == 422 and message in refused.text, refused.text
        assert "not-a-number-value" not in refused.text
        assert client.get(f"{WORKFLOWS}/{wid}/versions", headers=h).json() == []


def test_publish_is_refused_when_the_server_cannot_be_listed(app_client, tenant_headers, dev_allow_loopback):
    client, _ = app_client
    _, h = tenant_headers()
    register(client, h, url="http://127.0.0.1:9/mcp", name="gone")
    with hard_timeout(60):
        refused = _publish(client, h, _create(client, h, definition("gone")))
    assert refused.status_code == 422 and "the tools of MCP server 'gone' could not be listed (" in refused.text


def test_the_architect_page_saves_and_publishes_the_step(app_client, tenant_headers, dev_allow_loopback):
    client, _ = app_client
    _, h = tenant_headers()
    spec = {"name": "Adds", "id": "adds", "steps": [
        {"kind": "mcp_tool", "id": "sum", "server": "calc", "tool": "add", "params": {"a": 2}}]}
    with hard_timeout(60), ToolServer() as mcp:
        server = register(client, h, url=mcp.url, name="calc").json()
        saved = client.post("/api/v1/architect/workflows", json={"spec": spec, "publish": True}, headers=h)
        assert saved.status_code == 200, saved.text
        (version,) = client.get(f"{WORKFLOWS}/{saved.json()['workflow_id']}/versions", headers=h).json()
        assert version["spec"]["steps"][0]["pin"]["server_id"] == server["id"]
        form = client.get("/api/v1/architect/workflows/adds", headers=h)
        assert form.status_code == 200 and form.json()["spec"]["steps"][0]["kind"] == "mcp_tool", form.text
        bad = {**spec, "id": "other", "steps": [{**spec["steps"][0], "tool": "nope"}]}
        refused = client.post("/api/v1/architect/workflows", json={"spec": bad}, headers=h)
        assert refused.status_code == 422 and "mcp_tool_not_allowed" in refused.text, refused.text


def test_the_workflow_drafter_is_offered_the_tools_of_the_servers_and_keeps_a_step_on_one(
    api, dev_allow_loopback  # noqa: F811
):
    client, _, launcher, tenant_of = api
    _, h = tenant_of()
    step = {"kind": "mcp_tool", "id": "sum", "server": "calc", "tool": "add", "params": {"a": 1}}
    launcher.script = lambda _in: {
        "name": "Adds", "steps": [step, {**step, "id": "gone", "tool": "nope"}], "assumptions": []}
    with hard_timeout(60), ToolServer() as mcp:
        register(client, h, url=mcp.url, name="calc")
        drafted = draft_wf(client, h, "add two numbers")
    assert drafted.status_code == 200, drafted.text
    assert "MCP tools (server/tool): " in launcher.inputs[0] and "calc/add" in launcher.inputs[0]
    assert [s["id"] for s in drafted.json()["spec"]["steps"]] == ["sum"]
    assert drafted.json()["dropped"] == [{"kind": "mcp_tool", "id": "calc/nope"}]


def _allow_loopback(world, monkeypatch) -> None:
    """The real outbound policy from the environment, with 127.0.0.1 on the dev allowlist."""
    monkeypatch.setenv("EAP_MCP_DEV_ALLOW_HOSTS", "127.0.0.1")
    monkeypatch.delitem(world.app.dependency_overrides, get_outbound_policy)


def test_the_mcp_control_publish_lists_the_server(control_world, monkeypatch):  # noqa: F811
    _allow_loopback(control_world, monkeypatch)
    _, h = control_world.tenant_of()
    key = control_world.make_key(h, scopes=["agui:run", "manage"])
    with hard_timeout(60), ToolServer() as mcp:
        with control_world.rest() as client:
            assert client.post("/mcp-servers", json={"name": "calc", "url": mcp.url}, headers=h).status_code == 201
        saved = control_world.call(key, "workflow.save_draft", {"spec": definition("calc")})
        assert not saved.is_error, saved.data
        published = control_world.call(key, "workflow.publish", {"workflow_id": saved.data["id"]})
        assert not published.is_error, published.data
        assert published.data["spec"]["steps"][0]["pin"]["read_only"] is False


def test_an_agent_that_manages_workflows_validates_and_publishes_the_step(
    control_world, secrets_key, monkeypatch  # noqa: F811
):
    _allow_loopback(control_world, monkeypatch)
    bot = make_bot(control_world, secrets_key)
    with hard_timeout(90), ToolServer() as mcp:
        with control_world.rest() as client:
            assert client.post("/mcp-servers", json={"name": "calc", "url": mcp.url}, headers=bot.headers).status_code == 201
        wid = bot.create(definition("calc"))
        checked = bot.ok("validate", {"workflow_id": wid})
        assert checked["valid"] is True, checked
        assert any("not read-only" in w for w in checked["warnings"])
        assert "uses a new MCP server: calc" in bot.needs("publish", {"workflow_id": wid})
        assert bot.approved("publish", {"workflow_id": wid})["version"] == 1


def test_a_newly_used_server_is_in_the_publish_card_by_name_or_id_and_an_admin_grants_it(
    grants_world, monkeypatch  # noqa: F811
):
    world = grants_world
    world.use(world.engine)
    server_id = _server(world)
    schema = {"type": "object"}
    tool = ToolListing(schema, False, mcp_tool_schema_hash(schema, False))

    def listed(self, tenant_id, spec):
        return {s["server"]: ServerListing(server_id, "tickets", {"add": tool}) for s in spec["steps"]}

    monkeypatch.setattr(McpPublishListing, "__call__", listed)
    wid = _create(world.client, world.h("eve"), definition(server_id, input={}))
    url = f"{API}/workflows/{wid}"
    card = world.client.get(f"{url}/publish-grants", headers=world.h("eve")).json()
    assert card["newly_uses"]["mcp_servers"] == ["tickets"] and card["can_approve"] is False
    refused = world.client.post(f"{url}/versions", headers=world.h("eve"))
    assert refused.status_code == 403 and "an admin must approve" in refused.json()["detail"]
    done = world.client.post(f"{url}/versions", headers=world.h("ann"))
    assert done.status_code == 201, done.text
    access = world.client.get(f"{url}/access", headers=world.h("eve")).json()
    assert [(g["kind"], g["name"], g["used_by_latest"]) for g in access["grants"]] == [("mcp_server", "tickets", True)]
    (row,) = _audit(world, "grant_agent_use")
    assert row["detail"]["name"] == "mcp_server:tickets"
