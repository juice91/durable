"""`architect.set_up` (design: "Studio operations as cards", phase 1 operations): a Bot proposes creating the Architect's
built-in agents; the card says which model they use; approving creates them as the approver, once."""

from __future__ import annotations

import asyncio
import uuid

from eap_iam import Grant, ResourceRef
from eap_schemas.operations import Card

from eap_api.services import architect as architect_service

from .conftest import get_auth_header
from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import cleanup, use_openfga  # noqa: F401 - fixtures
from .test_operation_approval import audit, decide, decision_event, proposal, result_for_the_run, wait_for_approval
from .test_operations_assess import bot, clean_proposals, ok  # noqa: F401 - fixtures

pytestmark = requires_pg

SET_UP = "architect.set_up"


def propose(bot, *, why: str = "The Architect page says it is not set up."):  # noqa: F811
    call = uuid.uuid4().hex
    return call, ok(bot, "assess", {"operation": SET_UP, "args": {}, "why": why}, call=call)


def card(bot):  # noqa: F811
    call, answer = propose(bot)
    assert answer["status"] == "card", answer
    wait_for_approval(bot, call, answer["summary"])
    return call, answer["card_hash"]


def builtin_agents(bot) -> list[str]:  # noqa: F811
    return sorted(r[0] for r in bot.world.sql(
        "SELECT slug FROM agents WHERE tenant_id = :t AND builtin", t=bot.tenant))


def test_card_says_which_model_and_what_it_creates(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:echo")
    call, answer = propose(bot)
    assert answer["status"] == "card", answer
    stored = Card.model_validate(proposal(bot, call).card)
    assert stored.operation == SET_UP and stored.tier == 1 and stored.title == "Set up the Architect"
    assert stored.target.kind == "architect" and stored.target.studio_url.endswith("/architect")
    assert stored.effects == (
        "creates the built-in agents the Architect uses (the Architect, the agent drafter and the workflow drafter)",
        "uses model test:echo",
    )
    assert stored.undo == "the agents can be archived in Studio" and stored.needs == ("create agent",)
    assert stored.changes == () and stored.grants is None and stored.widens == ()
    assert "uses model test:echo" in answer["summary"]


def test_set_up_runs_as_the_approver_and_the_agents_exist_afterwards(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:echo")
    assert builtin_agents(bot) == []
    call, card_hash = card(bot)
    r = decide(bot, call, card_hash=card_hash, headers=get_auth_header(bot.tenant, "bob"))
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert len(builtin_agents(bot)) == 3
    with bot.world.rest() as c:
        state = c.get("/architect", headers=bot.headers).json()
    assert state["seeded"] is True and r.json()["operation"]["ids"] == {"architect_agent_id": state["architect_agent_id"]}
    created_by = bot.world.sql(
        "SELECT DISTINCT v.created_by FROM agent_versions v JOIN agents a ON a.id = v.agent_id"
        " WHERE a.tenant_id = :t AND a.builtin", t=bot.tenant)
    assert [row[0] for row in created_by] == ["bob"]
    assert [a for a in audit(bot) if a[0] == f"operation.{SET_UP}"][-1][:3] == (f"operation.{SET_UP}", "success", "bob")
    assert result_for_the_run(bot, call)["status"] == "succeeded"


def test_model_changed_since_the_card_is_changed_since_card(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:echo")
    call, card_hash = card(bot)
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:history")  # the card said echo
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert builtin_agents(bot) == [] and proposal(bot, call).status == "stale"
    assert decision_event(bot, call).type == "tool_denied"


def test_two_approvals_seed_once(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:echo")
    first, first_hash = card(bot)
    second, second_hash = card(bot)  # a second card for the same thing, written before either was approved
    assert decide(bot, first, card_hash=first_hash).status_code == 200
    again = decide(bot, first, card_hash=first_hash)  # the same card twice
    assert again.status_code == 409, again.text
    late = decide(bot, second, card_hash=second_hash)  # the other card: the world it described is gone
    assert late.status_code == 409 and late.json()["code"] == "changed_since_card", late.text
    assert len(builtin_agents(bot)) == 3


def test_already_set_up_and_no_model_are_refused_without_a_card(bot, monkeypatch):  # noqa: F811
    monkeypatch.setattr(architect_service, "seed_model", lambda: None)
    _, answer = propose(bot)
    assert (answer["status"], answer["code"]) == ("refused", "needs_studio"), answer
    assert "/architect" in answer["message"]
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:echo")
    architect_service.ensure_seed(bot.world.app.state.database_engine, bot.tenant, "alice")
    _, answer = propose(bot)
    assert (answer["status"], answer["code"]) == ("refused", "already_set_up")
    assert bot.world.sql("SELECT count(*) FROM operation_proposals WHERE tenant_id = :t AND status = 'open'", t=bot.tenant)[0][0] == 0


def test_approver_without_create_agent_gets_403(world, secrets_key, cleanup, monkeypatch):  # noqa: F811
    from .test_operations_assess import proposer

    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:echo")
    use_openfga(world, {"alice": {"admin"}, "vic": {"viewer"}})
    bot = proposer(world, secrets_key)
    asyncio.run(world.app.state.iam.policy.grant(Grant("vic", "approver", ResourceRef("agent", bot.agent_id, bot.tenant))))
    call, card_hash = card(bot)
    r = decide(bot, call, card_hash=card_hash, headers=get_auth_header(bot.tenant, "vic"))
    assert r.status_code in (403, 404), r.text
    assert builtin_agents(bot) == [] and proposal(bot, call).status == "open" and decision_event(bot, call) is None
    assert decide(bot, call, card_hash=card_hash).status_code == 200  # alice, an admin
    assert len(builtin_agents(bot)) == 3
