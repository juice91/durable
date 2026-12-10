"""`workflows__publish` with `publish_agents: true` (docs/agents/supervision.md, "Publishing the workflow's draft
agents"): the draft agents the workflow runs go with it, in one transaction, behind a person's approval card that
names them and what each newly gets."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from typing import Any

import pytest
from eap_iam import Grant, ResourceRef
from eap_run_store import AgentSupervisionStore
from eap_run_store.actor import RunActor
from sqlalchemy.orm import Session

from eap_api.services.errors import Conflict
from eap_api.services.workflows import WorkflowService

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import (  # noqa: F401 - fixtures
    Bot,
    bot,
    cleanup,
    make_bot,
    routine,
    step,
    trusted,
    use_openfga,
)

pytestmark = requires_pg


def agent_spec(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "instructions": f"I am {name}.", "model": {"provider": "test", "name": "echo"}, **extra}


def draft_agent(bot: Bot, name: str, slug: str | None = None, **extra: Any) -> str:  # noqa: F811
    with bot.world.rest() as c:
        r = c.post("/agents", json={"spec": agent_spec(name, **extra)}, headers=bot.headers)
    assert r.status_code == 201, r.text
    agent_id = r.json()["id"]
    if slug:
        bot.world.sql("UPDATE agents SET slug = :s WHERE id = :a", s=slug, a=agent_id)
    return agent_id


def redraft_agent(bot: Bot, agent_id: str, spec: dict[str, Any]) -> None:  # noqa: F811
    with bot.world.rest() as c:
        r = c.patch(f"/agents/{agent_id}", json={"spec": spec}, headers=bot.headers)
    assert r.status_code == 200, r.text


def runs_agents(*agent_ids: str, name: str = "Digest") -> dict[str, Any]:
    steps = [{"id": f"write_{n}", "type": "agent", "agent_id": a, "input": {"p": "write"}}
             for n, a in enumerate(agent_ids)]
    return routine(*steps, step("done"), name=name)


def agent_versions(bot: Bot, agent_id: str) -> list[tuple[int, str, str | None]]:  # noqa: F811
    return [tuple(r) for r in bot.world.sql(
        "SELECT version, created_by, created_via FROM agent_versions WHERE agent_id = :a ORDER BY version", a=agent_id)]


def workflow_versions(bot: Bot, workflow_id: str) -> int:  # noqa: F811
    return bot.world.sql("SELECT count(*) FROM workflow_versions WHERE workflow_id = :w", w=workflow_id)[0][0]


def nothing_published(bot: Bot, workflow_id: str, *agent_ids: str) -> None:  # noqa: F811
    assert workflow_versions(bot, workflow_id) == 0
    for agent_id in agent_ids:
        assert agent_versions(bot, agent_id) == []


def both(workflow_id: str) -> dict[str, Any]:
    return {"workflow_id": workflow_id, "publish_agents": True}


def asked(bot: Bot, args: dict[str, Any], run_id: str | None = None) -> tuple[str, dict[str, Any]]:  # noqa: F811
    """The assessment and the card of a publish: (the call id, what the API assessed)."""
    call = uuid.uuid4().hex
    found = bot.ok("publish/assess", args, call=call, run_id=run_id)
    assert found["needs_approval"], found
    bot.card("publish", args, call, run_id)
    return call, found


def item(bot: Bot, call: str, headers: dict[str, str] | None = None) -> dict[str, Any]:  # noqa: F811
    with bot.world.rest() as c:
        r = c.get(f"/approvals/{bot.run_id}/tool/{call}", headers=headers or bot.headers)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------------------------------- the happy path


def test_an_approved_publish_publishes_the_draft_agents_and_the_workflow(bot):  # noqa: F811
    writer, checker = draft_agent(bot, "Reply writer", "writer"), draft_agent(bot, "Checker", "checker")
    wid = bot.create(runs_agents(writer, checker))
    done = bot.approved("publish", both(wid))
    assert done["status"] == "published" and done["version"] == 1
    assert [(a["agent_id"], a["name"], a["slug"], a["version"]) for a in done["published_agents"]] == [
        (writer, "Reply writer", "writer", 1), (checker, "Checker", "checker", 1)]
    marker = f"agent:{bot.agent_id}:{bot.run_id}:workflow:{wid}"
    assert agent_versions(bot, writer) == agent_versions(bot, checker) == [(1, "alice", marker)]
    assert workflow_versions(bot, wid) == 1
    # the run the publish made possible: it is refused while an agent it runs has no published version
    assert bot.ok("run_now", {"workflow_id": wid}, call=uuid.uuid4().hex)["run_id"]


def test_the_workflow_may_be_named_by_its_slug(bot):  # noqa: F811
    writer = draft_agent(bot, "Writer")
    wid = bot.create(runs_agents(writer))
    bot.world.sql("UPDATE workflows SET slug = 'digest' WHERE id = :w", w=wid)
    assert bot.approved("publish", both("digest"))["workflow_id"] == wid
    assert [v for v, _, _ in agent_versions(bot, writer)] == [1]


def test_each_publish_is_audited_with_the_approval(bot):  # noqa: F811
    writer = draft_agent(bot, "Writer")
    wid = bot.create(runs_agents(writer))
    call, _ = asked(bot, both(wid))
    assert bot.decide(call).status_code == 200
    bot.ok("publish", both(wid), call=call)
    rows = bot.world.sql(
        "SELECT action, resource_kind, resource_id, actor_kind, on_behalf_of, run_id, detail FROM audit_log "
        "WHERE tenant_id = :t AND outcome = 'success' AND action IN ('publish_version', 'agent_workflow.publish') "
        "ORDER BY at, id", t=bot.tenant)
    # the Bot's own first publish by a person (make_bot) is not a run's: only the rows of this run count
    found = {(r[0], r[1], r[2]): r for r in rows if r[5] == bot.run_id}
    agent_row = found[("publish_version", "agents", writer)]
    assert (agent_row[3], agent_row[4]) == ("run", "alice")
    assert agent_row[6]["name"] == f"agent:{bot.agent_id}:{bot.run_id}:workflow:{wid}"
    assert agent_row[6]["reason"] == f"approval tool:{call}"
    assert found[("agent_workflow.publish", "workflow", wid)][6]["reason"] == f"approval tool:{call}"


# ------------------------------------------------------------------------------------------- when a person is asked


def test_publishing_agents_always_asks(trusted):  # noqa: F811
    writer = draft_agent(trusted, "Writer", "writer")
    wid = trusted.create(runs_agents(writer))
    trusted.approved("publish", both(wid))
    # With nothing left to publish but the workflow, `first_publish` lets it through, flag or no flag.
    trusted.ok("save_draft", {"workflow_id": wid, "spec": runs_agents(writer, name="Renamed")})
    assert trusted.needs("publish", both(wid)) == []
    # The same agents as the published version, so nothing widens; one of them has no published version again.
    trusted.world.sql("DELETE FROM agent_versions WHERE agent_id = :a", a=writer)
    assert trusted.needs("publish", both(wid)) == ["publishes a draft agent: 'Writer' (writer)"]
    assert trusted.refused("publish", both(wid), call=uuid.uuid4().hex) == (409, "approval_required")
    assert agent_versions(trusted, writer) == []


def test_an_approval_of_the_workflow_alone_does_not_publish_agents(bot):  # noqa: F811
    writer = draft_agent(bot, "Writer")
    wid = bot.create(runs_agents(writer))
    call, _ = asked(bot, {"workflow_id": wid})
    assert bot.decide(call).status_code == 200
    assert bot.refused("publish", both(wid), call=call) == (409, "approval_required")
    nothing_published(bot, wid, writer)


def test_a_card_assessed_before_the_option_existed_still_publishes(bot):  # noqa: F811
    """The recorded argument hash of a call without `publish_agents` is that of `{workflow_id}` alone."""
    wid = bot.create()
    call, _ = asked(bot, {"workflow_id": wid})
    kept = AgentSupervisionStore(bot.world.app.state.database_engine).assessment(bot.tenant, bot.run_id, call)
    old = json.dumps({"workflow_id": wid}, sort_keys=True, separators=(",", ":")).encode()
    assert kept is not None and kept.args_hash == hashlib.sha256(old).hexdigest()


def test_without_the_option_the_refusal_says_how(trusted):  # noqa: F811
    writer = draft_agent(trusted, "Writer", "writer")
    wid = trusted.create(runs_agents(writer))
    call, _ = asked(trusted, {"workflow_id": wid})
    assert trusted.decide(call).status_code == 200
    r = trusted.post("publish", {"workflow_id": wid}, call=call)
    assert r.status_code == 422, r.text
    body = r.json()
    assert body["code"] == "agent_not_published"
    assert body["detail"].startswith("call workflows__publish again with publish_agents: true")
    assert "has no published version ('writer', Writer)" in body["detail"]
    assert [a["agent_id"] for a in body["agents"]] == [writer]
    checked = trusted.ok("validate", {"workflow_id": wid})
    assert checked["valid"] is False and "publish_agents: true" in checked["errors"][0]
    nothing_published(trusted, wid, writer)


# ------------------------------------------------------------------------------------------- what the approval covers


def test_an_agent_draft_changed_after_the_approval_is_refused(bot):  # noqa: F811
    writer = draft_agent(bot, "Writer")
    wid = bot.create(runs_agents(writer))
    call, _ = asked(bot, both(wid))
    assert bot.decide(call).status_code == 200
    redraft_agent(bot, writer, agent_spec("Writer", tools=["clock.now"]))
    assert bot.refused("publish", both(wid), call=call) == (409, "changed_since_approval")
    nothing_published(bot, wid, writer)
    assert bot.approved("publish", both(wid))["version"] == 1  # asked again, for what it is now


def test_an_approval_given_while_the_draft_differed_approves_nothing(bot):  # noqa: F811
    """Edited after the card, approved, put back: what the approver's rights were checked against was not this."""
    writer = draft_agent(bot, "Writer")
    wid = bot.create(runs_agents(writer))
    call, _ = asked(bot, both(wid))
    redraft_agent(bot, writer, agent_spec("Writer", tools=["clock.now"]))
    assert bot.decide(call).status_code == 200
    redraft_agent(bot, writer, agent_spec("Writer"))
    assert bot.refused("publish", both(wid), call=call) == (409, "changed_since_approval")
    nothing_published(bot, wid, writer)


def test_a_publish_takes_only_the_agent_drafts_it_was_decided_on(bot):  # noqa: F811
    """The check inside the publish transaction: an edit between the approval check and the publish."""
    writer = draft_agent(bot, "Writer")
    wid = bot.create(runs_agents(writer))
    for expected in ({}, {writer: "stale"}, {writer: "stale", str(uuid.uuid4()): "gone"}):
        with Session(bot.world.app.state.database_engine) as db:
            with pytest.raises(Conflict) as refused:
                WorkflowService(db).publish(bot.tenant, "alice", wid, publish_agents=True, expected_agents=expected)
        assert refused.value.code == "changed_since_approval"
    nothing_published(bot, wid, writer)


# ------------------------------------------------------------------------------------------- who


def bot_with_openfga(world, secret: str, roles: dict[str, set[str]]) -> Bot:  # noqa: F811
    use_openfga(world, {"alice": {"admin"}, **roles})
    return make_bot(world, secret)


def grant(bot: Bot, subject: str, relation: str, kind: str, resource_id: str) -> None:  # noqa: F811
    asyncio.run(bot.world.app.state.iam.policy.grant(
        Grant(subject, relation, ResourceRef(kind, resource_id, bot.tenant))))


def test_an_approver_who_may_not_publish_an_agent_is_refused(world, secrets_key, cleanup):  # noqa: F811
    bot = bot_with_openfga(world, secrets_key, {"vic": set()})
    writer = draft_agent(bot, "Writer")
    wid = bot.create(runs_agents(writer))
    grant(bot, "vic", "approver", "agent", bot.agent_id)
    grant(bot, "vic", "editor", "workflow", wid)  # vic may publish the workflow, not the agent
    call, _ = asked(bot, both(wid))
    vic = {"Authorization": f"Bearer dev:{bot.tenant}:vic"}
    refused = bot.decide(call, headers=vic)
    assert refused.status_code in (403, 404), refused.text
    assert bot.refused("publish", both(wid), call=call) == (409, "approval_required")
    nothing_published(bot, wid, writer)
    grant(bot, "vic", "editor", "agent", writer)
    assert bot.decide(call, headers=vic).status_code == 200
    assert bot.ok("publish", both(wid), call=call)["version"] == 1


def test_a_run_whose_principal_may_not_publish_an_agent_is_refused(world, secrets_key, cleanup):  # noqa: F811
    bot = bot_with_openfga(world, secrets_key, {})
    writer = draft_agent(bot, "Writer")
    wid = bot.create(runs_agents(writer))
    key = bot.world.make_key(bot.headers, scopes=["mcp", "manage", "publish"],
                             agent_ids=[bot.agent_id], workflow_ids=[wid])  # the draft agent is not allowlisted
    key_id = key.split("_")[1]
    run_id = bot.new_run(RunActor(kind="api_key", subject=key_id, key_id=key_id))
    for path in ("publish/assess", "publish"):
        status, _ = bot.refused(path, both(wid), call="k1", run_id=run_id)
        assert status in (403, 404), path
    nothing_published(bot, wid, writer)
    assert ("agent_workflow.publish", "denied", wid) in bot.audit() or (
        "agent_workflow.publish", "failed", wid) in bot.audit()


# ------------------------------------------------------------------------------------------- the card


def test_the_card_names_the_agents_and_what_each_newly_gets(world, secrets_key, cleanup):  # noqa: F811
    bot = bot_with_openfga(world, secrets_key, {"eve": {"editor"}})
    with bot.world.rest() as c:
        made = c.post("/mcp-servers", json={"name": "tickets", "url": "https://example.com/mcp"}, headers=bot.headers)
        assert made.status_code in (200, 201), made.text
    writer = draft_agent(bot, "Reply writer", "writer", tools=["clock.now"],
                         mcp_tools=[{"server": "tickets", "tool": "search"}])
    checker = draft_agent(bot, "Checker", "checker")
    wid = bot.create(runs_agents(writer, checker))
    call, found = asked(bot, both(wid))
    summary = found["summary"]
    assert "Publish workflow 'Digest' as version 1" in summary
    assert "'Reply writer' (writer)" in summary and "'Checker' (checker)" in summary
    assert "model test:echo" in summary and "tools clock.now" in summary
    assert "MCP tickets (search)" in summary and "newly granted: MCP server `tickets`" in summary
    assert "publishes draft agents: 'Reply writer' (writer), 'Checker' (checker)" in found["reasons"][0]
    shown = item(bot, call)
    assert shown["grants"]["newly_uses"] == {"mcp_servers": ["tickets"], "secrets": []}
    assert shown["grants"]["can_approve"] is True

    grant(bot, "eve", "approver", "agent", bot.agent_id)
    eve = {"Authorization": f"Bearer dev:{bot.tenant}:eve"}
    assert item(bot, call, eve)["grants"]["can_approve"] is False
    assert bot.decide(call, headers=eve).status_code == 403  # a grant needs an admin
    nothing_published(bot, wid, writer, checker)

    assert bot.decide(call).status_code == 200
    assert bot.ok("publish", both(wid), call=call)["version"] == 1
    with bot.world.rest() as c:
        access = c.get(f"/agents/{writer}/access", headers=bot.headers).json()
    assert [g["name"] for g in access["grants"]] == ["tickets"]


def test_an_admins_approval_grants_what_a_non_admins_run_publishes(world, secrets_key, cleanup):  # noqa: F811
    bot = bot_with_openfga(world, secrets_key, {"eve": {"editor"}})
    with bot.world.rest() as c:
        made = c.post("/mcp-servers", json={"name": "tickets", "url": "https://example.com/mcp"}, headers=bot.headers)
        assert made.status_code in (200, 201), made.text
    writer = draft_agent(bot, "Writer", mcp_tools=[{"server": "tickets", "tool": "search"}])
    wid = bot.create(runs_agents(writer))
    grant(bot, "eve", "editor", "agent", writer)
    grant(bot, "eve", "editor", "workflow", wid)
    run_id = bot.new_run(RunActor(kind="user", subject="eve", on_behalf_of="eve", roles=("editor",)))
    call, _ = asked(bot, both(wid), run_id=run_id)  # a grant is needed: the card is asked all the same
    assert bot.decide(call, run_id=run_id).status_code == 200  # alice, an admin
    assert bot.ok("publish", both(wid), call=call, run_id=run_id)["version"] == 1
    assert [(v, by) for v, by, _ in agent_versions(bot, writer)] == [(1, "eve")]

