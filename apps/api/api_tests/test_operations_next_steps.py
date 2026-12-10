"""The hand-off report tells a Bot that can propose to propose what a person used to do in Studio (design: "Studio
operations as cards", phase 1 PR 7): `architect_report`'s `next_step` and `proposals`, and `ask_architect`'s
`architect_unavailable`. A run without `operations.propose` reads exactly what it read before."""

from __future__ import annotations

import json

from eap_api.services.operations import OPERATIONS  # noqa: F401 - the entries are registered by the import

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import Bot, cleanup, publish_by_person, routine, step, trusted  # noqa: F401 - fixtures
from .test_architect_handoff import (  # noqa: F401 - fixtures
    agent_step,
    architect_saved,
    architects_agent,
    ask,
    handed,
    redraft,
    saved,
    seeded,
)
from .test_failure_details import reply_flow
from .test_operations_assess import ok as assess_ok

pytestmark = requires_pg

PROPOSE = "operations.propose"


def can_propose(bot: Bot, allow: list[str] | None = None) -> None:  # noqa: F811
    """The Bot's published version lists `operations.propose` (and, with `allow`, the spec section that narrows it)."""
    bot.world.sql(
        "UPDATE agent_versions SET spec = jsonb_set(spec, '{tools}', CAST(:tools AS jsonb)) WHERE agent_id = :a",
        tools=json.dumps(["workflows.manage", PROPOSE]), a=bot.agent_id)
    if allow is not None:
        bot.world.sql(
            "UPDATE agent_versions SET spec = jsonb_set(spec, '{operations}', CAST(:o AS jsonb), true) WHERE agent_id = :a",
            o=json.dumps({"allow": allow}), a=bot.agent_id)


def revised_agent(bot: Bot, monkeypatch, *, workflow_changed: bool = False) -> tuple[str, str, dict]:  # noqa: F811
    """A hand-off that saved a new draft of a published agent the workflow runs: (workflow, agent, report baseline)."""
    seeded(bot, monkeypatch)
    monkeypatch.delenv("EAP_STUDIO_URL", raising=False)
    borrowed = architects_agent(bot, "persona", publish=True)
    wid = bot.create(agent_step(borrowed))
    publish_by_person(bot, wid)
    _briefed, base = handed(bot, wid)
    if workflow_changed:
        redraft(bot, wid, routine(
            {"id": "write", "type": "agent", "agent_id": borrowed, "input": {"p": "write better"}}, step("done")))
    with bot.world.rest() as c:
        spec = {"name": "persona", "instructions": "Shorter.", "model": {"provider": "test", "name": "echo"}}
        assert c.patch(f"/agents/{borrowed}", json={"spec": spec}, headers=bot.headers).status_code == 200
    architect_saved(bot, "h1", saved("persona", 3))
    return wid, borrowed, base


OLD_SENTENCE = (
    "A person has to publish the new draft of agent 'persona' on its page in Studio (/agents/{agent}/editor): until "
    "then runs use its version 1, and publishing the workflow leaves the draft alone. Nothing has been published.")


def test_without_the_tool_the_steps_are_byte_for_byte_as_before(trusted, monkeypatch):  # noqa: F811
    _wid, agent, base = revised_agent(trusted, monkeypatch)
    report = trusted.ok("architect_report", base, call="h1")
    assert report["next_step"] == OLD_SENTENCE.format(agent=agent)
    assert "proposals" not in report


def test_revised_agent_gets_an_agent_publish_hint_and_a_proposals_entry(trusted, monkeypatch):  # noqa: F811
    can_propose(trusted)
    _wid, agent, base = revised_agent(trusted, monkeypatch)
    report = trusted.ok("architect_report", base, call="h1")
    assert report["next_step"] == (
        f"Propose publishing it: operations__propose with operation agent.publish and args "
        f'{{"agent_id": "{agent}"}} (a person approves it on a card); until then runs use its version 1, and '
        "publishing the workflow leaves the draft alone. Nothing has been published.")
    assert "Studio" not in report["next_step"]
    (proposal,) = report["proposals"]
    assert proposal["operation"] == "agent.publish" and proposal["args"] == {"agent_id": agent}
    assert 0 < len(proposal["why"]) <= 500 and "persona" in proposal["why"]
    assert "publish_card" not in report  # publishing the workflow now would run the old version


def test_after_the_proposal_the_workflow_publish_is_a_call_not_studio(trusted, monkeypatch):  # noqa: F811
    can_propose(trusted)
    _wid, agent, base = revised_agent(trusted, monkeypatch, workflow_changed=True)
    report = trusted.ok("architect_report", base, call="h1")
    assert report["changed"] is True and "publish_card" not in report
    assert report["next_step"].endswith("Then call workflows__publish. Nothing has been published.")
    assert "Studio" not in report["next_step"] and report["proposals"][0]["args"] == {"agent_id": agent}


def test_the_hint_is_not_given_when_the_allow_list_leaves_agent_publish_out(trusted, monkeypatch):  # noqa: F811
    can_propose(trusted, allow=["run.cancel"])
    _wid, agent, base = revised_agent(trusted, monkeypatch)
    report = trusted.ok("architect_report", base, call="h1")
    assert report["next_step"] == OLD_SENTENCE.format(agent=agent) and "proposals" not in report


def test_architect_unavailable_mentions_set_up_only_with_the_tool(trusted):  # noqa: F811
    wid = reply_flow(trusted)
    plain = trusted.post("ask_architect", ask(wid), call="c1")
    assert plain.status_code == 409 and plain.json()["code"] == "architect_unavailable"
    assert plain.json()["detail"] == "the Architect is not set up here: ask a person to open the Architect page once"
    can_propose(trusted)
    proposing = trusted.post("ask_architect", ask(wid), call="c2")
    assert proposing.status_code == 409 and proposing.json()["code"] == "architect_unavailable"
    assert proposing.json()["detail"] == (
        "the Architect is not set up here: ask a person to open the Architect page once, or call operations__propose "
        "with operation architect.set_up; a person approves it on a card")


def test_the_proposed_args_are_accepted_by_assess(trusted, monkeypatch):  # noqa: F811
    can_propose(trusted)
    _wid, _agent, base = revised_agent(trusted, monkeypatch)
    (proposal,) = trusted.ok("architect_report", base, call="h1")["proposals"]
    answer = assess_ok(trusted, "assess", proposal, call="p1")
    assert answer["status"] == "card", answer
