"""`agent.publish` (design: "Studio operations as cards", phase 1 operations): a Bot proposes publishing an agent's draft; the
card shows what changes, who it affects and what it newly grants; approving publishes exactly that draft, as the approver."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest

from eap_iam import Grant, ResourceRef
from eap_schemas.operations import Card

from eap_api.services.agents import AgentService

from .conftest import get_auth_header
from .mcp_control_helpers import AGENT_SPEC
from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import cleanup, use_openfga  # noqa: F401 - fixtures
from .test_operation_approval import audit, decide, decision_event, proposal, result_for_the_run, wait_for_approval
from .test_operations_assess import bot, clean_proposals, ok  # noqa: F401 - fixtures

pytestmark = requires_pg

PUBLISH = "agent.publish"


def edit(bot, agent_id: str, **changes):  # noqa: F811
    """Save a changed draft of `agent_id` (through the control tool, as a person with a key would)."""
    key = bot.world.make_key(bot.headers, scopes=["mcp", "manage"])
    current = bot.world.call(key, "agent.get", {"agent_id": agent_id}).data
    spec = {**(current.get("draft_spec") or current.get("spec") or AGENT_SPEC), **changes}
    saved = bot.world.call(key, "agent.save_draft", {"agent_id": agent_id, "spec": spec})
    assert not saved.is_error, saved.data
    return spec


def target(bot, **changes) -> str:  # noqa: F811
    """A published agent whose draft then differs from its latest version by `changes`."""
    agent_id = bot.world.publish_agent(bot.headers)
    if changes:
        edit(bot, agent_id, **changes)
    return agent_id


def propose(bot, agent_id: str, *, why: str = "The new instructions are ready.", run_id: str | None = None):  # noqa: F811
    call = uuid.uuid4().hex
    answer = ok(bot, "assess", {"operation": PUBLISH, "args": {"agent_id": agent_id}, "why": why}, call=call, run_id=run_id)
    return call, answer


def card_of(bot, call: str) -> Card:  # noqa: F811
    return Card.model_validate(proposal(bot, call).card)


def card(bot, agent_id: str, **kw):  # noqa: F811
    call, answer = propose(bot, agent_id, **kw)
    assert answer["status"] == "card", answer
    wait_for_approval(bot, call, answer["summary"])
    return call, answer["card_hash"]


def versions(bot, agent_id: str) -> list[dict]:  # noqa: F811
    with bot.world.rest() as c:
        return c.get(f"/agents/{agent_id}/versions", headers=bot.headers).json()


# ------------------------------------------------------------------------------------------------------ the card


def test_card_has_diff_effects_grants_widens_and_undo(bot):  # noqa: F811
    agent_id = target(bot, instructions="Be brief.\nAnswer in French.", tools=["clock.now"])
    bot.world.publish_workflow(bot.headers, agent_id)  # a published workflow runs this agent
    call, answer = propose(bot, agent_id)
    assert answer["status"] == "card", answer
    card = card_of(bot, call)
    assert card.operation == PUBLISH and card.tier == 2
    assert card.title == "Publish agent 'Helper' as version 2"
    assert (card.target.kind, card.target.id, card.target.name) == ("agent", agent_id, "Helper")
    paths = {c.path: c for c in card.changes}
    assert paths["instructions"].kind == "changed" and "Answer in French." in paths["instructions"].after
    assert paths["tools[0]"].kind == "added" and paths["tools[0]"].after == "clock.now" and not card.changes_truncated
    assert "live for every run of this agent" in card.effects
    assert "1 published workflow runs this agent" in card.effects
    assert "costs model calls on every run" in card.effects
    assert any(e.startswith("instructions: ") and "added" in e for e in card.effects)  # the line diff, summarised
    assert card.widens == ("clock.now",)
    assert card.grants is None and card.warnings == ()
    assert card.undo == "restore version 1 (a person does it in Studio)"
    assert card.needs == ("publish on the agent; an admin when it newly uses a server or secret",)
    assert "The Bot says: The new instructions are ready." in answer["summary"]
    assert "Widens: clock.now" in answer["summary"] and "Undo: restore version 1" in answer["summary"]


def test_diff_is_masked_and_bounded(bot):  # noqa: F811
    secret = "sk-abcdefghijklmnopqrstuvwx"
    agent_id = target(bot, instructions=f"Use {secret} to call the service.")
    call, answer = propose(bot, agent_id)
    assert answer["status"] == "card"
    assert secret not in json.dumps(proposal(bot, call).card) and secret not in answer["summary"]
    assert "[REDACTED]" in json.dumps(proposal(bot, call).card)
    # A hundred changed fields are cut, and the card says so.
    wide = target(bot, tools=[f"clock.now{i}" for i in range(100)])
    cut_call, _ = propose(bot, wide)
    cut_card = card_of(bot, cut_call)
    assert len(cut_card.changes) == 40 and cut_card.changes_truncated
    assert len(cut_card.widens) == 40 and cut_card.widens[-1] == "and 61 more"
    assert "There are more changes than are listed here." in proposal(bot, cut_call).summary


# ------------------------------------------------------------------------------------------------------ approving


def test_publish_runs_in_the_approvers_identity_and_records_created_via(bot):  # noqa: F811
    agent_id = target(bot, instructions="New instructions.")
    call, card_hash = card(bot, agent_id)
    bob = get_auth_header(bot.tenant, "bob")
    r = decide(bot, call, card_hash=card_hash, headers=bob)
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert r.json()["operation"]["ids"] == {"agent_id": agent_id, "version": 2}
    (v1, v2) = sorted(versions(bot, agent_id), key=lambda v: v["version"])
    assert v2["created_by"] == "bob" and v2["spec"]["instructions"] == "New instructions."
    assert v2["created_via"] == f"agent:{bot.agent_id}:{bot.run_id}"
    assert [a for a in audit(bot) if a[0] == f"operation.{PUBLISH}"][-1][:3] == (f"operation.{PUBLISH}", "success", "bob")
    assert result_for_the_run(bot, call)["ids"] == {"agent_id": agent_id, "version": 2}


def test_draft_edited_after_the_card_is_changed_since_card_and_nothing_is_published(bot):  # noqa: F811
    agent_id = target(bot, instructions="What the card showed.")
    call, card_hash = card(bot, agent_id)
    edit(bot, agent_id, instructions="Edited after the card.")
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert len(versions(bot, agent_id)) == 1 and proposal(bot, call).status == "stale"
    assert decision_event(bot, call).type == "tool_denied"


def test_the_service_binding_also_refuses_a_race(bot, monkeypatch):  # noqa: F811
    agent_id = target(bot, instructions="What the card showed.")
    call, card_hash = card(bot, agent_id)
    original = AgentService.publish

    def racing(self, *a, **kw):  # the approval's rules passed; now the draft moves, just before the change is made
        bot.world.sql(
            "UPDATE agents SET draft_spec = jsonb_set(draft_spec, '{instructions}', '\"Raced.\"') WHERE id = :i", i=agent_id)
        return original(self, *a, **kw)

    monkeypatch.setattr(AgentService, "publish", racing)
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 200, r.text  # the approval is recorded; the change is what failed
    assert r.json()["operation"]["status"] == "failed" and r.json()["operation"]["code"] == "changed_since_approval"
    assert len(versions(bot, agent_id)) == 1
    assert proposal(bot, call).status == "failed"


# ------------------------------------------------------------------------------------------------------ refusals


def test_nothing_to_publish_archived_and_self_target_are_refused_without_a_card(bot):  # noqa: F811
    same = bot.world.publish_agent(bot.headers)  # the draft equals the latest version
    _, answer = propose(bot, same)
    assert (answer["status"], answer["code"]) == ("refused", "nothing_to_publish")
    archived = target(bot, instructions="Changed.")
    with bot.world.rest() as c:
        assert c.post(f"/agents/{archived}/archive", headers=bot.headers).status_code == 200
    _, answer = propose(bot, archived)
    assert (answer["status"], answer["code"]) == ("refused", "archived")
    edit(bot, bot.agent_id, instructions="The Bot edited itself.")
    _, answer = propose(bot, bot.agent_id)
    assert (answer["status"], answer["code"]) == ("refused", "self_target")
    _, answer = propose(bot, str(uuid.uuid4()))
    assert (answer["status"], answer["code"]) == ("refused", "not_found")
    # None of them has a card, and nothing was published.
    assert bot.world.sql("SELECT count(*) FROM operation_proposals WHERE tenant_id = :t AND status = 'open'", t=bot.tenant)[0][0] == 0


@pytest.mark.parametrize("draft", [
    {"tools": ["workflows.manage"]},
    {"tools": ["operations.propose"]},
    {"supervision": {"change_approval": "first_publish"}},
])
def test_widening_the_capability_set_is_needs_studio(bot, draft):  # noqa: F811
    agent_id = target(bot, **draft)
    _, answer = propose(bot, agent_id)
    assert (answer["status"], answer["code"]) == ("refused", "needs_studio"), answer
    assert f"/agents/{agent_id}" in answer["message"]
    assert len(versions(bot, agent_id)) == 1


def test_approver_without_publish_gets_403_and_nothing_is_written(world, secrets_key, cleanup):  # noqa: F811
    from .test_operations_assess import proposer

    use_openfga(world, {"alice": {"admin"}, "vic": {"viewer"}})
    bot = proposer(world, secrets_key)
    agent_id = bot.world.publish_agent(bot.headers)
    edit(bot, agent_id, instructions="Changed.")
    asyncio.run(world.app.state.iam.policy.grant(Grant("vic", "approver", ResourceRef("agent", bot.agent_id, bot.tenant))))
    call, card_hash = card(bot, agent_id)
    vic = get_auth_header(bot.tenant, "vic")  # may approve the Bot's runs, may not publish this agent
    r = decide(bot, call, card_hash=card_hash, headers=vic)
    assert r.status_code in (403, 404), r.text
    assert len(versions(bot, agent_id)) == 1 and proposal(bot, call).status == "open"
    assert decision_event(bot, call) is None
    assert decide(bot, call, card_hash=card_hash).status_code == 200  # alice, an admin
    assert len(versions(bot, agent_id)) == 2


def test_new_server_needs_an_admin_to_approve_and_the_approval_writes_the_grant(world, secrets_key, cleanup):  # noqa: F811
    from .test_operations_assess import proposer

    use_openfga(world, {"alice": {"admin"}, "eve": {"editor"}})
    bot = proposer(world, secrets_key)
    with bot.world.rest() as c:
        made = c.post("/mcp-servers", json={"name": "tickets", "url": "https://example.com/mcp"}, headers=bot.headers)
        assert made.status_code in (200, 201), made.text
    agent_id = bot.world.publish_agent(bot.headers)
    edit(bot, agent_id, mcp_tools=[{"server": "tickets", "tool": "list"}])
    asyncio.run(world.app.state.iam.policy.grant(Grant("eve", "approver", ResourceRef("agent", bot.agent_id, bot.tenant))))
    asyncio.run(world.app.state.iam.policy.grant(Grant("eve", "editor", ResourceRef("agent", agent_id, bot.tenant))))
    call, card_hash = card(bot, agent_id)
    stored = card_of(bot, call)
    assert stored.grants is not None and stored.grants["newly_uses"]["mcp_servers"] == ["tickets"]
    assert "can_approve" not in stored.grants and "message" not in stored.grants  # per viewer, never stored
    eve = get_auth_header(bot.tenant, "eve")
    refused = decide(bot, call, card_hash=card_hash, headers=eve)
    assert refused.status_code == 403 and "an admin must approve it" in refused.json()["detail"], refused.text
    assert len(versions(bot, agent_id)) == 1
    assert decide(bot, call, card_hash=card_hash).status_code == 200  # alice, an admin
    with bot.world.rest() as c:
        access = c.get(f"/agents/{agent_id}/access", headers=bot.headers).json()
    assert [g["name"] for g in access["grants"]] == ["tickets"]


# ------------------------------------------------------------------------------------------------------ hostile input


def test_hostile_agent_name_and_huge_instructions_are_bounded(bot):  # noqa: F811
    name = "<script>alert(1)</script> " + "n" * 70
    spec = {**AGENT_SPEC, "name": name}
    with bot.world.rest() as c:
        created = c.post("/agents", json={"spec": spec}, headers=bot.headers)
        assert created.status_code == 201, created.text
        agent_id = created.json()["id"]
        assert c.post(f"/agents/{agent_id}/versions", headers=bot.headers).status_code == 201
    edit(bot, agent_id, instructions="i\n" * 16_000)
    call, answer = propose(bot, agent_id)
    assert answer["status"] == "card", answer
    stored = card_of(bot, call)
    assert "\n" not in stored.title and len(stored.title) <= 200 and len(stored.target.name) <= 100
    assert "<script>" in stored.title or "<script>" in stored.target.name  # text stays text; the renderers draw it as text
    assert len(json.dumps(proposal(bot, call).card)) < 30_000 and len(answer["summary"]) < 30_000
    assert len(stored.changes) <= 40


def test_cross_tenant_agent_is_not_found(bot, world, secrets_key, cleanup):  # noqa: F811
    from .test_operations_assess import proposer

    other = proposer(world, secrets_key)
    theirs = other.world.publish_agent(other.headers)
    edit(other, theirs, instructions="Changed.")
    _, answer = propose(bot, theirs)
    assert (answer["status"], answer["code"]) == ("refused", "not_found")
