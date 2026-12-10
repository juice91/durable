"""A Bot hands a workflow problem to the Architect (docs/agents/supervision.md, "Handing a problem to the Architect"):
the `ask_architect` action of `POST /api/v1/agent-workflows/{action}` decides and briefs, and `architect_report` says
what the Architect changed."""

from __future__ import annotations

import json
import uuid
from typing import Any

from eap_api.services import architect as architect_service
from eap_api.services.access import Access
from eap_api.services.errors import Forbidden
from eap_run_store import AgentSupervisionStore, EventLog, RunStore
from eap_schemas.agent_tools import agent_tool_child_run_id

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import (  # noqa: F401 - fixtures
    BASE,
    REWORDED,
    Bot,
    bot,
    cleanup,
    make_bot,
    publish_by_person,
    routine,
    step,
    trusted,
    use_openfga,
)
from .test_failure_details import model_down, ran, reply_flow

pytestmark = requires_pg


def seeded(bot: Bot, monkeypatch) -> str:  # noqa: F811
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:echo")
    seed, _ = architect_service.ensure_seed(bot.world.app.state.database_engine, bot.tenant, "alice")
    return seed["architect_agent_id"]


def broken(bot: Bot, workflow_id: str) -> str:  # noqa: F811
    return ran(bot, workflow_id, ("done", "failed", None), status="failed", code="input_ref_missing",
               error="WorkflowStepError: a $ref in the step input does not resolve")


def ask(workflow_id: str, **kw: Any) -> dict[str, Any]:
    return {"workflow_id": workflow_id, "problem": "The last step cannot find the title.", **kw}


def redraft(bot: Bot, workflow_id: str, spec: dict[str, Any]) -> None:  # noqa: F811
    with bot.world.rest() as c:
        r = c.patch(f"/workflows/{workflow_id}", json={"spec": spec}, headers=bot.headers)
    assert r.status_code == 200, r.text


def data_of(brief: str) -> dict[str, Any]:
    return json.loads(brief.split("<handoff_data>\n", 1)[1].split("\n</handoff_data>", 1)[0])


def test_a_workflow_problem_is_briefed_for_the_architect(bot, monkeypatch):  # noqa: F811
    architect = seeded(bot, monkeypatch)
    wid = reply_flow(bot)
    run_id = broken(bot, wid)
    found = bot.ok("ask_architect", ask(wid, run_id=run_id), call="c1")
    assert found["status"] == "brief" and found["workflow_id"] == wid
    assert found["architect"] == {"agent_id": architect, "version": 1}
    slug = found["workflow_slug"]
    assert bot.world.sql("SELECT slug FROM workflows WHERE id = :w", w=wid)[0][0] == slug == "reply"
    assert found["baseline"]["revision"] >= 1
    data = data_of(found["brief"])
    assert data["workflow"]["id"] == slug and data["workflow"]["published_version"] == 1
    assert [s["id"] for s in data["workflow"]["draft"]["steps"]] == ["fetch", "pick", "done"]
    assert data["failure"]["classification"] == "workflow_definition" and data["failure"]["step_id"] == "done"
    assert data["recent_failures"]["failures_24h"] == 1
    assert data["problem"] == "The last step cannot find the title."
    assert "architect__save_workflow" in found["brief"] and "Do not publish" in found["brief"]
    assert "do-not-show" not in found["brief"]
    assert ("agent_workflow.ask_architect", "success", wid) in bot.audit()
    again = bot.ok("ask_architect", ask(wid), call="c2")  # without a run id: the latest failure
    assert again["workflow_slug"] == slug and data_of(again["brief"])["failure"]["run_id"] == run_id


def test_infrastructure_failures_are_refused(bot, monkeypatch):  # noqa: F811
    seeded(bot, monkeypatch)
    wid = reply_flow(bot)
    model = model_down(bot, wid)
    for args in (ask(wid, run_id=model), ask(wid)):
        r = bot.post("ask_architect", args, call="c1")
        assert r.status_code == 409 and r.json()["code"] == "infrastructure_failure", r.text
        assert "model_provider" in r.json()["detail"] and "report" in r.json()["detail"].lower()
    for code, error in (("run_stranded", "RunStranded: the run was stranded"),
                        ("http_timeout", "ToolError: the request timed out")):
        run_id = ran(bot, wid, ("fetch", "failed", None), status="failed", code=code, error=error)
        assert bot.refused("ask_architect", ask(wid, run_id=run_id), call="c2") == (409, "infrastructure_failure")
    # a run that did not fail does not hide what the latest failures are
    done = ran(bot, wid, status="failed", code="model_timeout", error="ReadTimeout: no answer")
    assert bot.refused("ask_architect", ask(wid, run_id=done), call="c3")[1] == "infrastructure_failure"
    assert bot.world.sql("SELECT slug FROM workflows WHERE id = :w", w=wid)[0][0] is None  # nothing was changed
    assert ("agent_workflow.ask_architect", "failed", wid) in bot.audit()


def test_a_workflow_without_a_failure_may_be_handed_over(bot, monkeypatch):  # noqa: F811
    seeded(bot, monkeypatch)
    wid = reply_flow(bot)
    model_down(bot, wid, ago=__import__("datetime").timedelta(hours=2))
    ran(bot, wid)  # it works again: the old outage is not the current problem
    assert data_of(bot.ok("ask_architect", ask(wid), call="c1")["brief"])["failure"] is None


def test_a_run_of_another_workflow_is_not_found(bot, monkeypatch):  # noqa: F811
    seeded(bot, monkeypatch)
    wid, other = reply_flow(bot), bot.create()
    publish_by_person(bot, other)
    run_id = broken(bot, wid)
    assert bot.refused("ask_architect", ask(other, run_id=run_id), call="c1")[0] == 404


def test_someone_elses_unpublished_draft_needs_confirmation(bot, monkeypatch):  # noqa: F811
    seeded(bot, monkeypatch)
    wid = bot.create(BASE)
    publish_by_person(bot, wid)
    redraft(bot, wid, REWORDED)  # a person's edit
    asked = bot.ok("ask_architect", ask(wid), call="c1")
    assert asked["status"] == "needs_confirmation"
    assert bot.ok("ask_architect", ask(wid, confirm=True), call="c2")["status"] == "brief"


def test_without_an_architect_the_bot_is_told(bot):  # noqa: F811
    wid = reply_flow(bot)
    assert bot.refused("ask_architect", ask(wid), call="c1") == (409, "architect_unavailable")


def test_only_someone_who_may_change_the_workflow_may_hand_it_over(world, secrets_key, cleanup, monkeypatch):  # noqa: F811
    mine, theirs = make_bot(world, secrets_key), make_bot(world, secrets_key)
    seeded(mine, monkeypatch)
    wid = reply_flow(theirs)
    assert mine.refused("ask_architect", ask(wid), call="c1")[0] == 404
    own = reply_flow(mine)
    nobody = mine.new_run(None)  # a schedule or a webhook: it changes nothing
    assert mine.refused("ask_architect", ask(own), call="c2", run_id=nobody) == (403, "no_actor")
    use_openfga(mine.world, {"alice": set()})
    assert mine.refused("ask_architect", ask(own), call="c3")[0] in (403, 404)


def test_the_report_says_what_changed_and_the_next_publish_asks(trusted, monkeypatch):  # noqa: F811
    seeded(trusted, monkeypatch)
    wid = trusted.create(BASE)
    trusted.approved("publish", {"workflow_id": wid})
    briefed = trusted.ok("ask_architect", ask(wid), call="c1")
    base = {"workflow_id": wid, "revision": briefed["baseline"]["revision"], "draft_hash": briefed["baseline"]["draft_hash"]}
    same = trusted.ok("architect_report", base, call="c2")
    assert same == {"workflow_id": wid, "changed": False}
    redraft(trusted, wid, REWORDED)  # the Architect's save
    report = trusted.ok("architect_report", base, call="c3")
    assert report["changed"] is True
    assert report["draft"]["steps_changed"] == ["fetch"] and report["draft"]["steps_added"] == []
    card = report["publish_card"]
    assert card["tool"] == "workflows__publish" and card["args"] == {"workflow_id": wid} and card["needs_approval"]
    managed = AgentSupervisionStore(trusted.world.app.state.database_engine).managed(trusted.tenant, trusted.agent_id, wid)
    assert managed.approved_version is None  # `first_publish` asks again after a hand-off
    assert trusted.world.sql("SELECT count(*) FROM workflow_versions WHERE workflow_id = :w", w=wid)[0][0] == 1
    assert trusted.needs("publish", {"workflow_id": wid})


# ------------------------------------------------------------------------------------- agents drafted in a hand-off


def agent_step(agent_id: str) -> dict[str, Any]:
    return routine({"id": "write", "type": "agent", "agent_id": agent_id, "input": {"p": "write"}}, step("done"))


def architects_agent(bot: Bot, slug: str, *, publish: bool = False, name: str | None = None) -> str:  # noqa: F811
    """An agent as the Architect saves one (it has a slug), its id."""
    spec = {"name": name or slug, "instructions": "Write.", "model": {"provider": "test", "name": "echo"},
            "tools": ["clock.now"]}
    with bot.world.rest() as c:
        r = c.post("/agents", json={"spec": spec}, headers=bot.headers)
        assert r.status_code == 201, r.text
        agent_id = r.json()["id"]
        if publish:
            assert c.post(f"/agents/{agent_id}/versions", headers=bot.headers).status_code == 201
    bot.world.sql("UPDATE agents SET slug = :s WHERE id = :a", s=slug, a=agent_id)
    return agent_id


def architect_saved(bot: Bot, call: str, *results: dict[str, Any]) -> None:  # noqa: F811
    """The child run of hand-off `call` and what its `architect__save_agent` calls answered."""
    engine = bot.world.app.state.database_engine
    child = agent_tool_child_run_id(bot.run_id, call)
    RunStore(engine).create_child_agent_run(bot.tenant, bot.agent_id, 1, "brief", uuid.UUID(child), bot.run_id, call)
    for n, result in enumerate(results):
        EventLog(engine).append(bot.tenant, uuid.UUID(child), f"tool:s{n}:result", "tool_result",
                                {"tool_call_id": f"s{n}", "tool_name": "architect__save_agent", "status": "ok",
                                 "content": result})


def saved(slug: str, revision: int = 1) -> dict[str, Any]:
    return {"id": slug, "version": None, "status": "draft", "revision": revision, "warnings": []}


def handed(bot: Bot, workflow_id: str, call: str = "h1") -> tuple[dict[str, Any], dict[str, Any]]:  # noqa: F811
    briefed = bot.ok("ask_architect", ask(workflow_id), call=call)
    base = {"workflow_id": workflow_id, "revision": briefed["baseline"]["revision"],
            "draft_hash": briefed["baseline"]["draft_hash"]}
    return briefed, base


def test_the_brief_says_which_agents_the_architect_may_draft(bot, monkeypatch):  # noqa: F811
    seeded(bot, monkeypatch)
    borrowed = architects_agent(bot, "persona", publish=True)
    architects_agent(bot, "unrelated", publish=True)
    wid = bot.create(agent_step(borrowed))
    briefed, _ = handed(bot, wid)
    assert briefed["agent_scope"] == {"create": True, "edit": ["persona", borrowed]}
    brief = briefed["brief"]
    assert "architect__save_agent" in brief and "never a reason to save nothing" in brief
    assert "'persona'" in brief and "'unrelated'" not in brief


def test_an_agent_with_someones_unpublished_changes_is_not_the_hand_offs_to_edit(bot, monkeypatch):  # noqa: F811
    seeded(bot, monkeypatch)
    borrowed = architects_agent(bot, "persona", publish=True)
    with bot.world.rest() as c:
        spec = {"name": "persona", "instructions": "Being rewritten.", "model": {"provider": "test", "name": "echo"}}
        assert c.patch(f"/agents/{borrowed}", json={"spec": spec}, headers=bot.headers).status_code == 200
    briefed, _ = handed(bot, bot.create(agent_step(borrowed)))
    assert briefed["agent_scope"] == {"create": True, "edit": []}


def drafted_writer(trusted: Bot, monkeypatch) -> tuple[str, str, dict[str, Any]]:  # noqa: F811
    """A hand-off that drafted a new agent and made the workflow run it: (workflow, agent, report baseline)."""
    seeded(trusted, monkeypatch)
    monkeypatch.setenv("EAP_STUDIO_URL", "https://studio.example.test/")
    borrowed = architects_agent(trusted, "persona", publish=True)
    wid = trusted.create(agent_step(borrowed))
    publish_by_person(trusted, wid)
    _briefed, base = handed(trusted, wid)
    writer = architects_agent(trusted, "writer", name="Reply writer")
    redraft(trusted, wid, agent_step(writer))
    architect_saved(trusted, "h1", {"error": {"code": "invalid_spec", "message": "no"}}, saved("writer"), saved("writer", 2))
    return wid, writer, base


def test_the_report_lists_the_drafted_agents_and_offers_the_publish_card(trusted, monkeypatch):  # noqa: F811
    wid, writer, base = drafted_writer(trusted, monkeypatch)
    report = trusted.ok("architect_report", base, call="h1")
    assert report["changed"] is True
    assert report["agents"] == [{
        "id": writer, "slug": "writer", "name": "Reply writer", "change": "created", "published": False,
        "published_version": None, "used_by_workflow": True, "tools": ["clock.now"],
        "studio_url": f"https://studio.example.test/agents/{writer}/editor",
    }]
    assert report["unpublished_agents"] == [{"id": writer, "slug": "writer", "name": "Reply writer"}]
    card = report["publish_card"]
    assert card["args"] == {"workflow_id": wid, "publish_agents": True} and card["needs_approval"]
    assert "'Reply writer' (writer)" in card["summary"]
    todo = report["next_step"]
    assert "workflows__publish with publish_agents: true" in todo and "Reply writer" in todo
    assert "a person approves" in todo and "Studio" not in todo and "Nothing has been published." in todo

    done = trusted.approved(card["tool"].removeprefix("workflows__"), card["args"])  # what the Bot does next
    assert [a["agent_id"] for a in done["published_agents"]] == [writer] and done["version"] == 2


def test_agents_the_runs_person_may_not_publish_are_published_in_studio(trusted, monkeypatch):  # noqa: F811
    wid, writer, base = drafted_writer(trusted, monkeypatch)
    real = Access.require

    def require(self, action, kind, resource_id):
        if (action, kind, resource_id) == ("publish", "agent", writer):
            raise Forbidden("not allowed", code="forbidden")
        real(self, action, kind, resource_id)

    monkeypatch.setattr(Access, "require", require)
    report = trusted.ok("architect_report", base, call="h1")
    assert "publish_card" not in report
    todo = report["next_step"]
    assert f"https://studio.example.test/workflows/{wid}" in todo and "Publish these agents too" in todo


def test_a_revised_published_agent_beside_a_new_one_is_still_published_by_hand_first(trusted, monkeypatch):  # noqa: F811
    seeded(trusted, monkeypatch)
    monkeypatch.delenv("EAP_STUDIO_URL", raising=False)
    borrowed = architects_agent(trusted, "persona", publish=True)
    wid = trusted.create(agent_step(borrowed))
    publish_by_person(trusted, wid)
    _briefed, base = handed(trusted, wid)
    writer = architects_agent(trusted, "writer", name="Reply writer")
    redraft(trusted, wid, routine(
        {"id": "write", "type": "agent", "agent_id": writer, "input": {"p": "write"}},
        {"id": "check", "type": "agent", "agent_id": borrowed, "input": {"p": "check"}}, step("done")))
    with trusted.world.rest() as c:
        spec = {"name": "persona", "instructions": "Shorter.", "model": {"provider": "test", "name": "echo"}}
        assert c.patch(f"/agents/{borrowed}", json={"spec": spec}, headers=trusted.headers).status_code == 200
    architect_saved(trusted, "h1", saved("writer"), saved("persona", 3))

    report = trusted.ok("architect_report", base, call="h1")
    assert "publish_card" not in report  # publishing now would run the persona's old version
    todo = report["next_step"]
    assert f"/agents/{borrowed}/editor" in todo
    assert "Then call workflows__publish with publish_agents: true" in todo and "Reply writer" in todo


def test_a_changed_published_agent_is_published_on_its_own_page(trusted, monkeypatch):  # noqa: F811
    seeded(trusted, monkeypatch)
    monkeypatch.delenv("EAP_STUDIO_URL", raising=False)
    borrowed = architects_agent(trusted, "persona", publish=True)
    wid = trusted.create(agent_step(borrowed))
    publish_by_person(trusted, wid)
    _briefed, base = handed(trusted, wid)
    with trusted.world.rest() as c:  # the Architect's save of the agent the workflow runs; the workflow stays
        spec = {"name": "persona", "instructions": "Shorter.", "model": {"provider": "test", "name": "echo"}}
        assert c.patch(f"/agents/{borrowed}", json={"spec": spec}, headers=trusted.headers).status_code == 200
    architect_saved(trusted, "h1", saved("persona", 3))

    report = trusted.ok("architect_report", base, call="h1")
    assert report["changed"] is False and "publish_card" not in report
    (agent,) = report["agents"]
    # the saved draft is not published; version 1 is what runs
    assert (agent["change"], agent["published"], agent["published_version"]) == ("changed", False, 1)
    assert agent["studio_url"] == f"/agents/{borrowed}/editor"  # no EAP_STUDIO_URL: the path
    assert "A person" in report["next_step"] and agent["studio_url"] in report["next_step"]


def test_a_report_of_another_call_lists_no_agent(trusted, monkeypatch):  # noqa: F811
    seeded(trusted, monkeypatch)
    wid = trusted.create(BASE)
    _briefed, base = handed(trusted, wid)
    architects_agent(trusted, "writer")
    architect_saved(trusted, "h1", saved("writer"))
    assert trusted.ok("architect_report", base, call="other") == {"workflow_id": wid, "changed": False}


def test_a_run_under_the_childs_id_that_is_not_the_calls_child_is_not_read(trusted, monkeypatch):  # noqa: F811
    seeded(trusted, monkeypatch)
    wid = trusted.create(BASE)
    _briefed, base = handed(trusted, wid)
    architects_agent(trusted, "writer")
    engine = trusted.world.app.state.database_engine
    impostor = uuid.UUID(agent_tool_child_run_id(trusted.run_id, "h1"))
    RunStore(engine).create_run(trusted.tenant, trusted.agent_id, 1, "hi", impostor)  # nobody's child
    EventLog(engine).append(trusted.tenant, impostor, "tool:s0:result", "tool_result",
                            {"tool_call_id": "s0", "tool_name": "architect__save_agent", "status": "ok",
                             "content": saved("writer")})
    assert trusted.ok("architect_report", base, call="h1") == {"workflow_id": wid, "changed": False}
