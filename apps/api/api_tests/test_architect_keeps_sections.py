"""An Architect page save keeps what its format cannot state (the Bot mark, supervision and every other section a person
set), and MCP control's `agent.list` can list the Bots."""

from __future__ import annotations

import asyncio

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_architect_api import API, SPEC, _no_hang, agent_row, api, save  # noqa: F401 - fixtures

pytestmark = requires_pg

SECTIONS = {
    "bot": {"template_id": "daily-news", "icon": "\U0001f4f0", "summary": "News."},
    "supervision": {"change_approval": "first_publish"},
    "limits": {"max_requests": 9},
    "input_processors": [{"type": "max_length", "config": {"max_chars": 900}}],
    "accept_client_context": True,
}


def person_edits(client, h, agent_id: str, **changes) -> None:
    draft = client.get(f"{API}/agents/{agent_id}", headers=h).json()["draft_spec"]
    tools = [*draft["tools"], "workflows.manage"]
    r = client.patch(f"{API}/agents/{agent_id}", json={"spec": {**draft, "tools": tools, **changes}}, headers=h)
    assert r.status_code == 200, r.text


def test_a_page_save_keeps_the_bot_its_supervision_and_the_other_sections(api):  # noqa: F811
    client, app, _, tenant_of = api
    tenant, h = tenant_of()
    r = save(client, h)
    assert r.status_code == 200, r.text
    agent_id = r.json()["agent_id"]
    person_edits(client, h, agent_id, **SECTIONS)
    before = agent_row(app, tenant, "greeter")["draft_spec"]

    r = save(client, h, {**SPEC, "instructions": "Greet people warmly."}, publish=True)
    assert r.status_code == 200, r.text
    after = agent_row(app, tenant, "greeter")["draft_spec"]
    assert after == {**before, "instructions": "Greet people warmly."}
    published = client.get(f"{API}/agents/{agent_id}/versions/1", headers=h).json()["spec"]
    assert published == after
    assert [a["id"] for a in client.get(f"{API}/agents", params={"kind": "bot"}, headers=h).json()] == [agent_id]


def test_a_page_save_writes_the_sections_it_states(api):  # noqa: F811
    client, app, _, tenant_of = api
    tenant, h = tenant_of()
    r = save(client, h, {**SPEC, "bot": {"icon": "A"}, "supervision": {"change_approval": "first_publish"}})
    assert r.status_code == 200, r.text
    draft = agent_row(app, tenant, "greeter")["draft_spec"]
    assert draft["bot"] == {"icon": "A"} and draft["supervision"]["change_approval"] == "first_publish"
    # `{}` for supervision states the defaults; the Bot section left out is kept.
    r = save(client, h, {**SPEC, "supervision": {}})
    assert r.status_code == 200, r.text
    draft = agent_row(app, tenant, "greeter")["draft_spec"]
    assert draft["bot"] == {"icon": "A"} and "supervision" not in draft


def test_a_page_save_that_cannot_be_merged_changes_nothing(api):  # noqa: F811
    client, app, _, tenant_of = api
    tenant, h = tenant_of()
    agent_id = save(client, h).json()["agent_id"]
    person_edits(client, h, agent_id, fallback_models=[{"provider": "test", "name": "ticket"}])
    before = agent_row(app, tenant, "greeter")["draft_spec"]
    r = save(client, h, {**SPEC, "model": "test:ticket"})
    assert r.status_code == 422 and r.json()["code"] == "agent_invalid", r.text
    assert agent_row(app, tenant, "greeter")["draft_spec"] == before


def test_mcp_agent_list_can_list_the_bots(world):  # noqa: F811
    _, h = world.tenant_of()
    key = world.make_key(h)
    plain = world.publish_agent(h)
    model = {"provider": "test", "name": "ticket"}
    with world.rest() as c:
        r = c.post("/agents", json={"spec": {"name": "Bot", "model": model, "bot": {}}}, headers=h)
    assert r.status_code == 201, r.text
    bot = r.json()["id"]
    assert {a["id"] for a in world.call(key, "agent.list").data["items"]} == {plain, bot}
    listed = world.call(key, "agent.list", {"kind": "bot"})
    assert [a["id"] for a in listed.data["items"]] == [bot] and listed.data["total"] == 1

    async def refused() -> bool:
        async with world.session(key) as client:
            return (await client.call_tool("agent.list", {"kind": "helper"}, raise_on_error=False)).is_error

    assert asyncio.run(refused())
