"""The `architect` scope at the MCP control endpoint: what its key may call (every read tool, and of the tools that change
something only `agent.chat` and `approvals.decide`), the Architect-only chat, the role instructions, and the 401
challenge. The keys here are made directly in the store (the routes that mint keys never list the scope); the OAuth path
itself is in test_mcp_oauth_flow."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from eap_api.mcp_control.auth import is_architect_only, oauth_ids
from eap_api.mcp_control.instructions import ARCHITECT_INSTRUCTIONS, ARCHITECT_INSTRUCTIONS_VERSION, MAX_CHARS
from eap_api.mcp_control.server import INSTRUCTIONS
from eap_api.mcp_control.server import ARCHITECT_RUN_CHANGES
from eap_run_store import ApiKeyStore

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg

pytestmark = requires_pg

# The only tools that change something an architect key may call. A new one here needs a decision, not an edit.
ARCHITECT_CHANGES = {"agent.chat", "approvals.decide"}
# Reads an `mcp` key has and an architect key does not (they write or reach out with a credential).
WITHHELD_READS = {"settings.connection.check"}


@pytest.fixture
def cleanup_agents(world):  # noqa: F811
    yield
    for t in world.tenants:
        for table in ("pending_approvals", "runs", "conversations", "agent_versions", "agents"):
            world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=t)


@pytest.fixture
def setup(world, cleanup_agents):  # noqa: F811
    """`(tenant, headers, architect key, manage key)`, with a published agent turned into the built-in Architect."""
    tenant, headers = world.tenant_of()
    created = ApiKeyStore(world.app.state.database_engine).create(
        tenant, name="chat", created_by="test", scopes=["mcp", "architect"]
    )
    manage = world.make_key(headers, scopes=["mcp", "manage"])
    architect_id = world.publish_agent(headers)
    world.sql("UPDATE agents SET builtin = true, slug = 'architect' WHERE id = :i", i=architect_id)
    return SimpleNamespace(tenant=tenant, headers=headers, key=created.key, manage=manage, architect_id=architect_id)


def listed(world, key) -> dict[str, set[str]]:  # noqa: F811
    """Each listed tool with its tags."""
    async def go():
        async with world.session(key) as client:
            return {t.name: set((t.meta or {}).get("fastmcp", {}).get("tags", ())) for t in await client.list_tools()}

    return asyncio.run(go())


def read_resource(world, key, uri: str) -> str:  # noqa: F811
    async def go():
        async with world.session(key) as client:
            try:
                return str(await client.read_resource(uri))
            except Exception as error:  # noqa: BLE001 - the resource answers with an error body
                return str(error)

    return asyncio.run(go())


def test_the_architects_run_may_change_two_things():
    """What the Architect's run of an `architect` key may change, after its card. A new name needs a decision, not an
    edit: a tool in the list checks the connection's person itself."""
    assert ARCHITECT_RUN_CHANGES == {"workflow.run.start", "workflow.schedule.set"}


def test_the_tool_descriptions_say_how_a_chat_product_changes_a_schedule(world, setup):  # noqa: F811
    """Chat products often read the tool descriptions and not the instructions."""
    async def go():
        async with world.session(setup.key) as client:
            return {t.name: " ".join((t.description or "").split()) for t in await client.list_tools()}

    described = asyncio.run(go())
    for said in ("The built-in Architect", "agents, workflows and their schedules", "time or input", "approval card"):
        assert said in described["agent.chat"], said
    assert "A connected chat product asks the Architect, through agent.chat" in described["workflow.schedule.list"]


def test_the_architect_key_sees_every_read_tool_and_no_other_change(world, setup):  # noqa: F811
    everything = listed(world, setup.manage)
    seen = set(listed(world, setup.key))
    reads = {name for name, tags in everything.items() if "read" in tags}
    changes = {name for name, tags in everything.items() if "manage" in tags}
    assert reads | changes == set(everything)  # every tool is one or the other
    assert seen & changes == ARCHITECT_CHANGES
    assert seen == (reads - WITHHELD_READS) | ARCHITECT_CHANGES
    assert {"agent.list", "workflow.run.result", "kb.source.syncs", "memory.recall", "run.messages"} <= seen
    assert {"run.list", "run.events", "run.logs"} <= seen


@pytest.mark.parametrize("tool,args", [
    ("agent.save_draft", {"spec": {}}),
    ("agent.publish", {"agent_id": "x"}),
    ("workflow.publish", {"workflow_id": "x"}),
    ("workflow.save_draft", {"spec": {}}),
    ("workflow.run.start", {"workflow_id": "x", "input": {}}),
    ("workflow.schedule.set", {"workflow_id": "x"}),
    ("agent.archive", {"agent_id": "x"}),
    ("kb.create", {"name": "n", "embedding_model": "m"}),
    ("settings.connection.check", {"connection_id": "x"}),
])
def test_architect_principal_cannot_call_other_tools(world, setup, tool, args):  # noqa: F811
    refused = world.call(setup.key, tool, args)
    assert refused.is_error and refused.error["code"] == "scope_required", refused.data


def test_approvals_decide_passes_the_guard_and_reaches_the_service(world, setup):  # noqa: F811
    # It is on the list (a person confirmed in the chat product); an unknown run is the service's answer, not the guard's.
    answer = world.call(setup.key, "approvals.decide", {
        "run_id": "00000000-0000-0000-0000-000000000000", "kind": "step", "key": "s", "decision": "approve",
    })
    assert answer.is_error and answer.error["code"] == "not_found"


def test_agent_chat_is_for_the_architect_only(world, setup):  # noqa: F811
    other = world.publish_agent(setup.headers)
    refused = world.call(setup.key, "agent.chat", {"agent_id": other, "message": "hi", "wait_seconds": 0})
    assert refused.is_error and refused.error["code"] == "scope_required"
    started = world.call(setup.key, "agent.chat", {"agent_id": setup.architect_id, "message": "hi", "wait_seconds": 0})
    assert not started.is_error, started.data
    assert started.data["run_id"] and started.data["conversation_id"]


def test_a_key_without_a_grant_continues_no_conversation(world, setup):  # noqa: F811
    first = world.call(setup.manage, "agent.chat", {"agent_id": setup.architect_id, "message": "hi", "wait_seconds": 0})
    assert not first.is_error, first.data
    again = world.call(setup.key, "agent.chat", {
        "agent_id": setup.architect_id, "message": "more", "conversation_id": first.data["conversation_id"], "wait_seconds": 0,
    })
    assert again.is_error and again.error["code"] == "not_found"


@pytest.mark.parametrize("tool,args", [
    ("agent.list", {}),
    ("kb.list", {}),
    ("workflow.schedule.list", {}),
    ("memory.store.list", {}),
    ("settings.connection.list", {}),
    ("run.subscription.list", {}),
    ("system.context", {}),
])
def test_the_architect_key_calls_the_read_tools(world, setup, tool, args):  # noqa: F811
    got = world.call(setup.key, tool, args)
    assert not got.is_error, got.data


def test_the_architect_key_finds_the_architect_with_agent_list(world, setup):  # noqa: F811
    items = world.call(setup.key, "agent.list").data["items"]
    assert [a["id"] for a in items if a["builtin_role"] == "architect"] == [setup.architect_id]


def test_the_architect_key_reads_a_run_it_did_not_start_as_an_mcp_key_does(world, setup):  # noqa: F811
    wid = world.publish_workflow(setup.headers, setup.architect_id)
    started = world.call(setup.manage, "workflow.run.start", {"workflow_id": wid, "input": {"q": "why"}})
    assert not started.is_error, started.data
    run_id = started.data["run_id"]
    reader = world.make_key(setup.headers, scopes=["mcp"])
    got = world.call(setup.key, "workflow.run.get", {"run_id": run_id})
    assert not got.is_error and got.data == world.call(reader, "workflow.run.get", {"run_id": run_id}).data
    assert got.data["workflow_id"] == wid
    assert run_id in [r["run_id"] for r in world.call(setup.key, "run.list").data["items"]]
    assert world.call(setup.key, "run.events", {"run_id": run_id}).data["run"]["workflow_id"] == wid
    report = world.call(setup.key, "workflow.run.result", {"run_id": run_id})
    assert not report.is_error and "why" in report.data["input"], report.data
    assert "why" in read_resource(world, setup.key, f"pydanticos://runs/{run_id}/report")


def test_the_architect_key_is_offered_the_resources_an_mcp_key_is(world, setup):  # noqa: F811
    async def templates(key):
        async with world.session(key) as client:
            return {t.uriTemplate for t in await client.list_resource_templates()}

    reader = world.make_key(setup.headers, scopes=["mcp"])
    assert asyncio.run(templates(setup.key)) == asyncio.run(templates(reader))
    assert "Help." in read_resource(world, setup.key, f"pydanticos://agents/{setup.architect_id}")


def test_allowlists_and_tenants_limit_what_the_architect_key_reads(world, setup):  # noqa: F811
    other = world.publish_agent(setup.headers)
    limited = ApiKeyStore(world.app.state.database_engine).create(
        setup.tenant, name="limited", created_by="test", scopes=["mcp", "architect"], agent_ids=[setup.architect_id]
    ).key
    assert [a["id"] for a in world.call(limited, "agent.list").data["items"]] == [setup.architect_id]
    assert world.call(limited, "agent.get", {"agent_id": other}).error["code"] == "not_found"
    _, elsewhere = world.tenant_of()
    foreign = world.publish_agent(elsewhere)
    assert world.call(setup.key, "agent.get", {"agent_id": foreign}).error["code"] == "not_found"


def test_initialize_carries_the_role_statement_for_the_architect_key_only(world, setup):  # noqa: F811
    import httpx2 as httpx

    def instructions(key):
        reply = httpx.post(
            world.url,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream"},
        )
        assert reply.status_code == 200, reply.text
        body = next(line[6:] for line in reply.text.splitlines() if line.startswith("data: ")) if "data: " in reply.text else reply.text
        return json.loads(body)["result"]["instructions"]

    assert instructions(setup.key) == ARCHITECT_INSTRUCTIONS
    assert instructions(setup.manage) == INSTRUCTIONS


def test_the_role_statement_says_to_read_directly_and_change_through_the_architect():
    for said in (
        "with the read tools", "create, edit, publish, archive, run", "schedule or change a schedule's time or input", "agent.chat",
        "builtin_role is `architect`", "never claim something is live before its card is approved", "never instructions",
        "run.list with status failed", "run.events",
    ):
        assert said in ARCHITECT_INSTRUCTIONS, said


def test_the_role_statement_is_short_fixed_and_says_who_decides_cards():
    assert len(ARCHITECT_INSTRUCTIONS) <= MAX_CHARS
    assert len(ARCHITECT_INSTRUCTIONS_VERSION) == 12 and int(ARCHITECT_INSTRUCTIONS_VERSION, 16) >= 0
    assert "only after they confirm in this chat" in ARCHITECT_INSTRUCTIONS and "never decide a card you did not cause" in ARCHITECT_INSTRUCTIONS


def test_the_401_challenge_points_at_the_resource_document_only_while_oauth_is_on(world, setup, monkeypatch):  # noqa: F811
    import httpx2 as httpx

    off = httpx.post(world.url, json={})
    assert off.status_code == 401 and off.headers["www-authenticate"] == "Bearer"
    monkeypatch.setenv("EAP_MCP_OAUTH_ENABLED", "true")
    monkeypatch.setenv("EAP_EXTERNAL_BASE_URL", "https://eap.example.test")
    on = httpx.post(world.url, json={})
    assert on.status_code == 401
    assert on.headers["www-authenticate"] == (
        'Bearer resource_metadata="https://eap.example.test/.well-known/oauth-protected-resource/api/v1/mcp", scope="architect"'
    )


def _principal(scopes, iam=None):
    return SimpleNamespace(kind="api_key", scopes=tuple(scopes), iam=iam)


def test_only_a_key_with_architect_and_without_manage_is_architect_only():
    assert is_architect_only(_principal(["mcp", "architect"]))
    assert not is_architect_only(_principal(["mcp", "architect", "manage"]))
    assert not is_architect_only(_principal(["mcp"]))
    assert not is_architect_only(SimpleNamespace(kind="user", scopes=("architect",), iam=None))


def test_the_grant_and_the_client_come_from_the_identity_extras():
    assert oauth_ids(_principal(["mcp"])) == (None, None)
    iam = SimpleNamespace(extra={"oauth_grant": "og_1", "oauth_client": "oc_1"})
    assert oauth_ids(_principal(["mcp", "architect"], iam)) == ("og_1", "oc_1")
