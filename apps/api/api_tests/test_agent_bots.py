"""Bots: agents whose spec has a `bot` section, in the agent responses and `GET /api/v1/agents?kind=bot`."""

from __future__ import annotations

from .iam_model_engine import DenyAll
from .run_helpers import requires_pg
from .test_iam_p2b_wave1 import world  # noqa: F401 - fixtures
from .test_runs import (  # noqa: F401 - fixtures
    _no_hang,
    deltas,
    fake_dbos,
    pg,
    stream_settings,
    tenant_of,
)

pytestmark = requires_pg

PLAIN = {"name": "Plain", "instructions": "Help.", "model": {"provider": "test", "name": "ticket"}}
BOT = {**PLAIN, "name": "News", "bot": {"template_id": "daily-news", "icon": "\U0001f4f0", "summary": "每日新聞"}}


def create(client, headers, spec, publish=True) -> str:
    r = client.post("/api/v1/agents", json={"spec": spec}, headers=headers)
    assert r.status_code == 201, r.text
    agent_id = r.json()["id"]
    if publish:
        r = client.post(f"/api/v1/agents/{agent_id}/versions", headers=headers)
        assert r.status_code == 201, r.text
    return agent_id


def listed(client, headers, **params) -> dict[str, dict]:
    r = client.get("/api/v1/agents", headers=headers, params=params)
    assert r.status_code == 200, r.text
    return {a["id"]: a for a in r.json()}


def patch(client, headers, agent_id, spec) -> None:
    r = client.patch(f"/api/v1/agents/{agent_id}", json={"spec": spec}, headers=headers)
    assert r.status_code == 200, r.text


def test_a_published_bot_shows_what_it_runs(pg, tenant_of):
    client, _ = pg
    _, h = tenant_of()
    spec = {**BOT, "tools": ["clock.now"], "supervision": {"change_approval": "first_publish"}}
    agent_id = create(client, h, spec)
    for agent in (client.get(f"/api/v1/agents/{agent_id}", headers=h).json(), listed(client, h, kind="bot")[agent_id]):
        assert agent["bot"] == BOT["bot"]
        summary = agent["latest_spec_summary"]
        assert summary["bot"] == BOT["bot"]
        assert summary["model"] == {"provider": "test", "name": "ticket"}
        assert summary["capabilities"] == ["clock.now"]
        assert summary["supervision"] == {
            "change_approval": "first_publish", "notify_on": ["attention", "failure", "approval_needed"],
            "on_failure": {"mode": "notify_only"},
        }


def test_an_agent_without_the_section_is_as_before(pg, tenant_of):
    client, _ = pg
    _, h = tenant_of()
    agent_id = create(client, h, PLAIN)
    agent = client.get(f"/api/v1/agents/{agent_id}", headers=h).json()
    assert agent["bot"] is None and "bot" not in agent["draft_spec"]
    assert set(agent["latest_spec_summary"]) == {"version", "model", "tool_count", "spec_hash"}
    version = client.get(f"/api/v1/agents/{agent_id}/versions/1", headers=h).json()
    assert "bot" not in version["spec"]


def test_kind_bot_lists_only_bots_by_the_spec_that_runs(pg, tenant_of):
    client, _ = pg
    _, h = tenant_of()
    published = create(client, h, BOT)
    blank = create(client, h, {**PLAIN, "bot": {}})
    draft_only = create(client, h, BOT, publish=False)
    marked_in_draft = create(client, h, PLAIN)
    patch(client, h, marked_in_draft, BOT)
    unmarked_in_draft = create(client, h, BOT)
    patch(client, h, unmarked_in_draft, PLAIN)
    plain = create(client, h, PLAIN)

    bots = listed(client, h, kind="bot")
    assert set(bots) == {published, blank, draft_only, unmarked_in_draft}
    assert set(listed(client, h)) == {published, blank, draft_only, marked_in_draft, unmarked_in_draft, plain}
    assert bots[blank]["bot"] == {} and bots[blank]["latest_spec_summary"]["bot"] == {}
    assert bots[draft_only]["bot"] == BOT["bot"] and bots[draft_only]["latest_spec_summary"] is None
    assert bots[unmarked_in_draft]["bot"] == BOT["bot"]  # still what runs
    assert listed(client, h)[marked_in_draft]["bot"] is None

    # Publishing the draft is what changes the list.
    assert client.post(f"/api/v1/agents/{marked_in_draft}/versions", headers=h).status_code == 201
    assert client.post(f"/api/v1/agents/{unmarked_in_draft}/versions", headers=h).status_code == 201
    assert set(listed(client, h, kind="bot")) == {published, blank, draft_only, marked_in_draft}


def test_kind_bot_follows_the_archive_and_the_tenant(pg, tenant_of):
    client, _ = pg
    _, h = tenant_of()
    _, other = tenant_of()
    agent_id = create(client, h, BOT)
    assert listed(client, other, kind="bot") == {}
    assert listed(client, h, kind="bot", archived="true") == {}
    assert client.post(f"/api/v1/agents/{agent_id}/archive", headers=h).status_code == 200
    assert listed(client, h, kind="bot") == {}
    assert set(listed(client, h, kind="bot", archived="true")) == {agent_id}


def test_an_unknown_kind_and_a_bad_section_are_422(pg, tenant_of):
    client, _ = pg
    _, h = tenant_of()
    assert client.get("/api/v1/agents", headers=h, params={"kind": "helper"}).status_code == 422
    r = client.post("/api/v1/agents", json={"spec": {**PLAIN, "bot": {"template_id": "Not Valid"}}}, headers=h)
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"][:4] == ["body", "spec", "bot", "template_id"]
    assert listed(client, h) == {}


def test_kind_bot_shows_what_the_caller_may_see(world):  # noqa: F811
    world.use(world.engine)
    agent_id = create(world.client, world.h("ann"), BOT)
    assert set(listed(world.client, world.h("vic"), kind="bot")) == {agent_id}
    world.use(DenyAll())
    assert listed(world.client, world.h("ann"), kind="bot") == {}
