"""MCP control: `link.resolve` (tools_links) and the Architect's reach to it through its run token."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_architect_control_seam import seed_architect, token

pytestmark = requires_pg

REGEX = {"kind": "regex", "pattern": "refund", "negate": True}
STUDIO = "https://studio.example.test"


@pytest.fixture
def links_world(world, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO + "/")
    yield world
    for t in world.tenants:
        world.sql("DELETE FROM eval_suites WHERE tenant_id = :t", t=t)


@pytest.fixture
def architect_rows(world):  # noqa: F811
    """The rows `seed_architect` adds, removed before the world's own clean-up (the agent's versions go first)."""
    yield
    for t in world.tenants:
        world.sql("DELETE FROM runs WHERE tenant_id = :t", t=t)
        world.sql("DELETE FROM agent_versions WHERE agent_id IN (SELECT id FROM agents WHERE tenant_id = :t)", t=t)
        world.sql("DELETE FROM agents WHERE tenant_id = :t", t=t)


def keys(world):
    tenant, h = world.tenant_of()
    return tenant, h, world.make_key(h), world.make_key(h, scopes=["agui:run", "manage"])


def test_a_test_suite_link_resolves_under_both_routes(links_world):
    """The 2026-12-06 failure: `<studio>/datasets/<id>` is a test suite; the route is `/test-suites/<id>` now and old links still resolve."""
    world = links_world
    _, h, read_key, manage_key = keys(world)
    agent_id = world.publish_agent(h)
    suite = world.call(manage_key, "eval.suite.create", {"name": "Refunds", "agent_id": agent_id, "evaluators": [REGEX]}).data
    world.call(manage_key, "eval.case.add", {"suite_id": suite["id"], "name": "c1", "input": "hi"})
    for link in (f"{STUDIO}/datasets/{suite['id']}", f"/datasets/{suite['id']}", f"{STUDIO}/test-suites/{suite['id']}",
                 f"/agents/{agent_id}/tests?suite={suite['id']}"):
        reply = world.call(read_key, "link.resolve", {"url": link})
        assert not reply.is_error, (link, reply.data)
        assert reply.data["kind"] == "test_suite" and reply.data["id"] == suite["id"] and reply.data["name"] == "Refunds"
        assert reply.data["studio_url"] == f"{STUDIO}/test-suites/{suite['id']}"
        assert reply.data["target_kind"] == "agent" and reply.data["target_id"] == agent_id and reply.data["case_count"] == 1
    assert world.call(read_key, "link.resolve", {"url": f"{STUDIO}/datasets/{suite['id']}"}).data["host_verified"] is True
    assert world.call(read_key, "link.resolve", {"url": f"/datasets/{suite['id']}"}).data["host_verified"] is False


def test_each_resource_kind_resolves_with_its_name(links_world):
    world = links_world
    _, h, read_key, manage_key = keys(world)
    agent_id = world.publish_agent(h)
    workflow_id = world.publish_workflow(h, agent_id)
    kb = world.call(manage_key, "kb.create", {"name": "Handbook", "embedding_model": "test:hash"}).data
    run = world.call(manage_key, "workflow.run.start", {"workflow_id": workflow_id, "input": {"q": "hi"}}).data
    with world.rest() as c:
        conv = c.post(f"/agents/{agent_id}/conversations", json={"title": "Hello thread"}, headers=h)
        assert conv.status_code in (200, 201), conv.text
        conversation_id = conv.json()["id"]
        server = c.post("/mcp-servers", json={"name": "crm", "url": "https://mcp.example.test/mcp"}, headers=h)
        assert server.status_code in (200, 201), server.text
        server_id = server.json()["id"]
    store_id = str(uuid.uuid4())
    cases = {
        f"/agents/{agent_id}/editor": ("agent", agent_id, "Helper"),
        f"/agents/{agent_id}/chat/{conversation_id}": ("agent_conversation", conversation_id, "Hello thread"),
        f"/workflows/{workflow_id}": ("workflow", workflow_id, "Echo flow"),
        f"/workflows/{workflow_id}/schedules": ("workflow", workflow_id, "Echo flow"),
        f"/workflows/{workflow_id}/runs/{run['run_id']}": ("workflow_run", run["run_id"], "Echo flow"),
        f"/traces?trace={run['run_id']}&tab=events": ("run", run["run_id"], "Echo flow"),
        f"/knowledge/{kb['id']}": ("knowledge_base", kb["id"], "Handbook"),
        f"/mcp/{server_id}": ("mcp_server", server_id, "crm"),
        f"/approvals?approval={run['run_id']}:ask": ("approval", run["run_id"], "Echo flow"),
        f"/memory/{store_id}": ("memory_store", store_id, None),
    }
    for link, (kind, ident, name) in cases.items():
        reply = world.call(read_key, "link.resolve", {"url": STUDIO + link})
        assert not reply.is_error, (link, reply.data)
        assert (reply.data["kind"], reply.data["id"], reply.data["name"]) == (kind, ident, name), link
        assert reply.data["studio_url"].startswith(STUDIO + "/")
    run_reply = world.call(read_key, "link.resolve", {"url": f"/workflows/{workflow_id}/runs/{run['run_id']}"}).data
    assert run_reply["workflow_id"] == workflow_id and run_reply["run_kind"] == "workflow" and run_reply["status"]
    conv_reply = world.call(read_key, "link.resolve", {"url": f"/agents/{agent_id}/chat/{conversation_id}"}).data
    assert conv_reply["agent_id"] == agent_id and conv_reply["agent_name"] == "Helper"


def test_what_is_not_a_link_or_not_found_is_said_plainly(links_world):
    world = links_world
    _, h, read_key, _ = keys(world)
    agent_id = world.publish_agent(h)
    for text in ("", "hello", "/agents", "/settings?tab=members", f"https://elsewhere.example.test/agents/{agent_id}"):
        reply = world.call(read_key, "link.resolve", {"url": text})
        assert reply.is_error and reply.error["code"] == "not_a_studio_link", (text, reply.data)
    assert "not this platform's Studio" in world.call(read_key, "link.resolve", {"url": f"https://elsewhere.example.test/agents/{agent_id}"}).error["message"]
    missing = world.call(read_key, "link.resolve", {"url": f"/datasets/{uuid.uuid4()}"})
    assert missing.is_error and missing.error["code"] == "not_found" and "test suite" in missing.error["message"]
    assert world.call(read_key, "link.resolve", {"url": "/agents/not-a-uuid"}).error["code"] == "not_found"
    assert world.call(read_key, "link.resolve", {"url": f"/workflows/{uuid.uuid4()}/runs/{uuid.uuid4()}"}).error["code"] == "not_found"


def test_links_do_not_cross_tenants_or_a_keys_allowlist(links_world):
    world = links_world
    _, h, _, manage_key = keys(world)
    _, _, other_read, _ = keys(world)
    mine, other = world.publish_agent(h), world.publish_agent(h)
    suite = world.call(manage_key, "eval.suite.create", {"name": "theirs", "agent_id": other}).data["id"]
    workflow = world.publish_workflow(h, other)
    for link in (f"/agents/{mine}", f"/datasets/{suite}", f"/workflows/{workflow}"):
        assert world.call(other_read, "link.resolve", {"url": link}).error["code"] == "not_found", link
    restricted = world.make_key(h, scopes=["agui:run", "manage"], agent_ids=[mine])
    assert not world.call(restricted, "link.resolve", {"url": f"/agents/{mine}"}).is_error
    assert world.call(restricted, "link.resolve", {"url": f"/agents/{other}"}).error["code"] == "not_found"
    assert world.call(restricted, "link.resolve", {"url": f"/datasets/{suite}"}).error["code"] == "not_found"


def test_without_a_studio_url_a_link_is_taken_by_its_path(world, monkeypatch):  # noqa: F811
    monkeypatch.delenv("EAP_STUDIO_URL", raising=False)
    _, h, read_key, _ = keys(world)
    agent_id = world.publish_agent(h)
    reply = world.call(read_key, "link.resolve", {"url": f"https://any.example.test/agents/{agent_id}"})
    assert not reply.is_error and reply.data["host_verified"] is False and reply.data["studio_url"] == f"/agents/{agent_id}"


def test_the_architect_can_call_it_with_its_run_token(links_world, secrets_key, architect_rows):  # noqa: F811
    """The Architect's `control__link_resolve`: a read tool, listed and callable with the run token."""
    from eap_schemas.architect import control_tool_name

    world = links_world
    tenant, h = world.tenant_of()
    agent_id = world.publish_agent(h)
    run_id = seed_architect(world, tenant)
    bearer = token(secrets_key, tenant, run_id)

    async def listed():
        async with world.session(bearer) as client:
            return {t.name: set((t.meta or {}).get("fastmcp", {}).get("tags", ())) for t in await client.list_tools()}

    tags = asyncio.run(listed())
    assert tags["link.resolve"] == {"read", "architect"} and control_tool_name("link.resolve") == "control__link_resolve"
    reply = world.call(bearer, "link.resolve", {"url": f"{STUDIO}/agents/{agent_id}"})
    assert not reply.is_error, reply.data
    assert (reply.data["kind"], reply.data["id"], reply.data["name"]) == ("agent", agent_id, "Helper")
