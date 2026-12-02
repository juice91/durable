"""A Bot hands a workflow problem to the Architect (docs/agents/supervision.md, "Handing a problem to the Architect"):
the `ask_architect` action of `POST /api/v1/agent-workflows/{action}` decides and briefs, and `architect_report` says
what the Architect changed."""

from __future__ import annotations

import json
from typing import Any

from eap_api.services import architect as architect_service
from eap_run_store import AgentSupervisionStore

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
