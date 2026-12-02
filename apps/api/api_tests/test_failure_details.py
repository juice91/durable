"""Why a Bot's workflows failed (docs/agents/supervision.md, "Why a run failed"): the `runs` and `run_detail` actions of
`POST /api/v1/agent-workflows/{action}`, and the `failure` of `GET /api/v1/runs/{run_id}`."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from eap_run_store import EventLog, RunStore

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import (  # noqa: F401 - fixtures
    Bot,
    bot,
    cleanup,
    fetch,
    make_bot,
    publish_by_person,
    routine,
    step,
    use_openfga,
)

pytestmark = requires_pg

HTTP_500 = "ModelHTTPError: the model provider returned HTTP 500"


def reply_flow(bot: Bot) -> str:  # noqa: F811
    """fetch (http.request) -> pick (agent) -> done (returns a field of what was fetched); published."""
    agent_id = bot.world.publish_agent(bot.headers)
    spec = routine(
        fetch("fetch", "https://api.example.com/a"),
        {"id": "pick", "type": "agent", "agent_id": agent_id, "input": {"p": {"$ref": "steps.fetch.output"}}},
        step("done", value={"$ref": "steps.fetch.output.json.title"}),
        name="Reply",
    )
    workflow_id = bot.create(spec)
    publish_by_person(bot, workflow_id)
    return workflow_id


def ran(
    bot: Bot, workflow_id: str, *steps: tuple[str, str, Any], status: str = "completed", code: str | None = None,  # noqa: F811
    error: str | None = None, ago: timedelta = timedelta(minutes=1), extra: dict[str, Any] | None = None,
    parent: str | None = None,
) -> str:
    """A finished workflow run as the worker records it. `steps`: (step id, "completed" | "failed", output)."""
    engine = bot.world.app.state.database_engine
    runs, events = RunStore(engine), EventLog(engine)
    run_id = uuid.uuid4()
    runs.create_workflow_run(bot.tenant, workflow_id, 1, '{"secret_input": "do-not-show"}', run_id)
    failed_step = None
    for step_id, outcome, output in steps:
        events.append(bot.tenant, run_id, f"step:{step_id}:started", "step_started",
                      {"step_id": step_id, "step_type": "tool", "input": {"hidden": "do-not-show"}})
        if outcome == "completed":
            events.append(bot.tenant, run_id, f"step:{step_id}:completed", "step_completed",
                          {"step_id": step_id, "output": output})
        else:
            failed_step = step_id
            events.append(bot.tenant, run_id, f"step:{step_id}:failed", "step_failed",
                          {"step_id": step_id, "status": status, "error": error, "error_code": code})
    if status in ("failed", "needs_attention"):
        events.append(bot.tenant, run_id, "end", "run_failed",
                      {**(extra or {}), "status": status, "error": error, "error_code": code, "step_id": failed_step})
    else:
        events.append(bot.tenant, run_id, "end", "run_completed", {"output": '"do-not-show"', "result": "do-not-show"})
    runs.set_status(bot.tenant, run_id, status, None if error else '"do-not-show"', error)
    at = datetime.now(timezone.utc) - ago
    bot.world.sql("UPDATE runs SET created_at = :at, started_at = :at, finished_at = :end WHERE id = :r",
                  at=at, end=at + timedelta(seconds=5), r=str(run_id))
    return str(run_id)


def model_down(bot: Bot, workflow_id: str, **kw: Any) -> str:  # noqa: F811
    return ran(bot, workflow_id, ("fetch", "completed", {"status": 200, "ok": True, "json": {"title": "t"}}),
               ("pick", "failed", None), status="failed", code="model_http_error", error=HTTP_500, **kw)


def test_runs_say_which_step_failed_why_and_how_often(bot):  # noqa: F811
    wid = reply_flow(bot)
    ran(bot, wid, ("fetch", "completed", {"status": 200, "ok": True}), ago=timedelta(days=10))
    old = model_down(bot, wid, ago=timedelta(days=3))
    first = model_down(bot, wid, ago=timedelta(hours=2))
    last = model_down(bot, wid, ago=timedelta(minutes=3))

    found = bot.ok("runs", {"workflow_id": wid})
    assert [r["run_id"] for r in found["runs"]][:3] == [last, first, old]
    newest = found["runs"][0]
    assert newest["status"] == "failed" and newest["workflow_version"] == 1
    assert newest["started_at"] < newest["ended_at"]
    assert newest["failure"] == {
        "step_id": "pick", "step_type": "agent", "tool_id": None, "error_code": "model_http_error",
        "classification": "model_provider", "error": HTTP_500,
    }
    assert found["summary"] == {
        "failures_24h": 2, "failures_7d": 3, "consecutive_failures": 3, "latest_failures_share_classification": True,
        "latest_classification": "model_provider",
    }
    assert found["runs"][-1]["status"] == "completed" and "failure" not in found["runs"][-1]
    assert "do-not-show" not in str(found)


def test_mixed_failures_a_success_and_a_cancel(bot):  # noqa: F811
    wid = reply_flow(bot)
    model_down(bot, wid, ago=timedelta(hours=5))
    ran(bot, wid, ago=timedelta(hours=4))  # a success ends the streak
    ran(bot, wid, ("done", "failed", None), status="failed", code="input_ref_missing",
        error="WorkflowStepError: a $ref in the step input does not resolve", ago=timedelta(hours=3))
    ran(bot, wid, status="failed", code="run_cancelled", error="RunCancelled: the run was cancelled",
        ago=timedelta(hours=2))  # a person's cancel is neither a failure nor a success
    model_down(bot, wid, ago=timedelta(hours=1))
    summary = bot.ok("runs", {"workflow_id": wid})["summary"]
    assert summary == {
        "failures_24h": 3, "failures_7d": 3, "consecutive_failures": 2, "latest_failures_share_classification": False,
        "latest_classification": "model_provider",
    }


def test_runs_filter_by_status_and_time_and_are_bounded(bot):  # noqa: F811
    wid = reply_flow(bot)
    old = model_down(bot, wid, ago=timedelta(days=2))
    new = model_down(bot, wid, ago=timedelta(hours=1))
    done = ran(bot, wid, ago=timedelta(minutes=1))
    only_failed = bot.ok("runs", {"workflow_id": wid, "status": ["failed"]})["runs"]
    assert [r["run_id"] for r in only_failed] == [new, old]
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    assert [r["run_id"] for r in bot.ok("runs", {"workflow_id": wid, "since": since})["runs"]] == [done, new]
    one = bot.ok("runs", {"workflow_id": wid, "limit": 1})
    assert [r["run_id"] for r in one["runs"]] == [done] and one["more"] is True
    for bad in ({"limit": 51}, {"limit": 0}, {"status": ["nope"]}, {"since": "yesterday"}):
        assert bot.refused("runs", {"workflow_id": wid, **bad}) == (422, "invalid_arguments"), bad


def test_run_detail_is_the_step_timeline_without_inputs_or_outputs(bot):  # noqa: F811
    wid = reply_flow(bot)
    run_id = model_down(bot, wid)
    found = bot.ok("run_detail", {"run_id": run_id})
    assert (found["run_id"], found["workflow_id"], found["status"]) == (run_id, wid, "failed")
    assert found["failure"]["step_id"] == "pick" and found["failure"]["classification"] == "model_provider"
    assert [(s["step_id"], s["step_type"], s["tool_id"], s["status"]) for s in found["steps"]] == [
        ("fetch", "tool", "http.request", "completed"), ("pick", "agent", None, "failed")]
    assert found["steps"][1]["error_code"] == "model_http_error" and found["steps"][1]["classification"] == "model_provider"
    assert found["steps"][1]["error"] == HTTP_500 and found["steps"][0]["started_at"]
    assert found["summary"]["consecutive_failures"] == 1 and found["truncated"] is False
    assert "do-not-show" not in str(found)


def test_a_long_timeline_is_cut_to_its_end(bot):  # noqa: F811
    wid = reply_flow(bot)
    steps = tuple((f"s{n}", "completed", None) for n in range(140))
    run_id = ran(bot, wid, *steps, ("pick", "failed", None), status="failed", code="model_timeout",
                 error="ReadTimeout: the model did not respond in time")
    found = bot.ok("run_detail", {"run_id": run_id})
    assert found["truncated"] is True and len(found["steps"]) == 100 and found["steps"][-1]["step_id"] == "pick"


def test_a_refusing_site_is_not_the_workflows_fault(bot):  # noqa: F811
    wid = reply_flow(bot)
    error = "WorkflowStepError: a $ref in the step input does not resolve"
    refused = ran(bot, wid, ("fetch", "completed", {"status": 403, "ok": False, "text": "do-not-show"}),
                  ("done", "failed", None), status="failed", code="input_ref_missing", error=error)
    answered = ran(bot, wid, ("fetch", "completed", {"status": 200, "ok": True, "json": {}}),
                   ("done", "failed", None), status="failed", code="input_ref_missing", error=error)
    assert bot.ok("run_detail", {"run_id": refused})["failure"]["classification"] == "external_service"
    assert bot.ok("run_detail", {"run_id": answered})["failure"]["classification"] == "workflow_definition"


def test_a_tools_own_words_and_credentials_never_come_through(bot):  # noqa: F811
    wid = reply_flow(bot)
    run_id = ran(bot, wid, ("fetch", "failed", None), status="failed", code="upstream_said_no",
                 error="ToolError: body: <html>password hunter2</html>")
    keyed = ran(bot, wid, ("pick", "failed", None), status="failed", code="something_new",
                error="Boom: Authorization: Bearer abcdefgh12345678abcdefgh")
    shown = str([bot.ok("run_detail", {"run_id": run_id}), bot.ok("runs", {"workflow_id": wid}),
                 bot.ok("run_detail", {"run_id": keyed})])
    assert "hunter2" not in shown and "abcdefgh12345678" not in shown


def test_a_run_without_an_end_event_is_the_platforms(bot):  # noqa: F811
    wid = reply_flow(bot)
    engine = bot.world.app.state.database_engine
    run_id = uuid.uuid4()
    runs = RunStore(engine)
    runs.create_workflow_run(bot.tenant, wid, 1, "{}", run_id)
    assert runs.mark_enqueue_failed(bot.tenant, run_id)
    failure = bot.ok("run_detail", {"run_id": str(run_id)})["failure"]
    assert (failure["classification"], failure["error_code"], failure["step_id"]) == ("platform", "run_not_started", None)


def test_only_a_run_of_a_workflow_the_run_may_read(world, secrets_key, cleanup):  # noqa: F811
    mine, theirs = make_bot(world, secrets_key), make_bot(world, secrets_key)
    wid = reply_flow(theirs)
    run_id = model_down(theirs, wid)
    assert mine.refused("runs", {"workflow_id": wid})[0] == 404
    assert mine.refused("run_detail", {"run_id": run_id})[0] == 404
    assert mine.refused("run_detail", {"run_id": str(uuid.uuid4())})[0] == 404
    assert mine.refused("run_detail", {"run_id": "not-an-id"})[0] == 404
    assert mine.refused("run_detail", {"run_id": mine.run_id})[0] == 404  # an agent run is not a workflow run
    assert theirs.ok("run_detail", {"run_id": run_id})["run_id"] == run_id


def test_a_run_whose_person_may_not_read_the_workflow_sees_nothing(bot):  # noqa: F811
    wid = reply_flow(bot)
    run_id = model_down(bot, wid)
    use_openfga(bot.world, {"alice": set()})
    assert bot.refused("runs", {"workflow_id": wid})[0] in (403, 404)
    assert bot.refused("run_detail", {"run_id": run_id})[0] in (403, 404)


def test_reading_failures_asks_nobody_and_changes_nothing(bot):  # noqa: F811
    wid = reply_flow(bot)
    run_id = model_down(bot, wid)
    before = bot.audit()
    bot.ok("runs", {"workflow_id": wid})
    bot.ok("run_detail", {"run_id": run_id})
    assert bot.audit() == before
    assert bot.refused("runs/assess", {"workflow_id": wid}, call="c1")[0] == 404


def test_the_run_api_carries_the_classification(bot):  # noqa: F811
    wid = reply_flow(bot)
    failed = model_down(bot, wid)
    done = ran(bot, wid)
    with bot.world.rest() as c:
        got = c.get(f"/runs/{failed}", headers=bot.headers)
        ok = c.get(f"/runs/{done}", headers=bot.headers)
    assert got.json()["failure"] == {
        "step_id": "pick", "step_type": "agent", "tool_id": None, "error_code": "model_http_error",
        "classification": "model_provider", "error": HTTP_500,
    }
    assert "failure" not in ok.json()
