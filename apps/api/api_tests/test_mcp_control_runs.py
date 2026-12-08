"""Reading runs over MCP. `run.list`, `run.events` and `run.logs`: finding a failed run and saying why (filters, paging,
size caps, key allowlists and tenants). Those, `workflow.run.result` and the run report resource: that no secret
reference or credential comes back."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from eap_api.services.logs import LokiEntry, LokiUnavailable, get_log_source
from eap_run_store import ApiKeyStore, EventLog, RunStore

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg

pytestmark = requires_pg

# Obviously fake, in the shapes the platform masks.
REFERENCE = "secret:billing-token"
HEADER_VALUE = "not-a-real-header-value"
BEARER = "Bearer not-a-real-bearer-value"


def start(world, key, workflow_id: str, q: str = "why") -> str:  # noqa: F811
    started = world.call(key, "workflow.run.start", {"workflow_id": workflow_id, "input": {"q": q}})
    assert not started.is_error, started.data
    return started.data["run_id"]


def stores(world):  # noqa: F811
    engine = world.app.state.database_engine
    return RunStore(engine), EventLog(engine)


def fail_run(world, tenant: str, run_id: str, *, step_input: dict | None = None, error: str = "tool exploded") -> str:  # noqa: F811
    """The events a worker records when a run's agent step fails; returns the step's child run id."""
    runs, events = stores(world)
    child = str(uuid.uuid4())
    rid = uuid.UUID(run_id)
    events.append(tenant, rid, "start", "run_started", {})
    events.append(tenant, rid, "step:ask:started", "step_started", {
        "step_id": "ask", "step_type": "agent", "input": step_input or {"p": "why"}, "child_run_id": child,
    })
    events.append(tenant, rid, "step:ask:failed", "step_failed", {
        "step_id": "ask", "status": "failed", "error": error, "error_code": "tool_failed",
    })
    events.append(tenant, rid, "end", "run_failed", {"error": error, "error_code": "tool_failed", "step_id": "ask"})
    runs.set_status(tenant, rid, "failed", error=error)
    return child


@pytest.fixture
def setup(world):  # noqa: F811
    tenant, headers = world.tenant_of()
    agent_id = world.publish_agent(headers)
    workflow_id = world.publish_workflow(headers, agent_id)
    manage = world.make_key(headers, scopes=["manage"])
    reader = world.make_key(headers)
    return SimpleNamespace(
        tenant=tenant, headers=headers, agent_id=agent_id, workflow_id=workflow_id, manage=manage, key=reader
    )


def listed(world, key, **args) -> dict:  # noqa: F811
    got = world.call(key, "run.list", args)
    assert not got.is_error, got.data
    return got.data


def read(world, key, run_id: str, **args) -> dict:  # noqa: F811
    got = world.call(key, "run.events", {"run_id": run_id, **args})
    assert not got.is_error, got.data
    return got.data


# -- run.list ----------------------------------------------------------------------------------------------------------


def test_run_list_finds_the_failed_run_with_its_name_and_short_error(world, setup):  # noqa: F811
    ok = start(world, setup.manage, setup.workflow_id)
    bad = start(world, setup.manage, setup.workflow_id)
    fail_run(world, setup.tenant, bad, error="first line of the error\nsecond line with detail")
    items = listed(world, setup.key, status="failed")["items"]
    assert [i["run_id"] for i in items] == [bad]
    item = items[0]
    assert (item["kind"], item["workflow_id"], item["name"]) == ("workflow", setup.workflow_id, "Echo flow")
    assert item["status"] == "failed" and item["display_status"] == "failed"
    assert item["error"] == "first line of the error" and item["created_at"] and item["finished_at"]
    assert "input" not in item and "output" not in item
    assert [i["run_id"] for i in listed(world, setup.key)["items"]] == [bad, ok]  # newest first


def test_run_list_filters_by_target_kind_status_and_time(world, setup):  # noqa: F811
    other = world.publish_workflow(setup.headers, setup.agent_id)
    first = start(world, setup.manage, setup.workflow_id)
    second = start(world, setup.manage, other)
    runs, _ = stores(world)
    turn = uuid.uuid4()
    runs.create_run(setup.tenant, uuid.UUID(setup.agent_id), 1, "hi", turn)
    fail_run(world, setup.tenant, first)

    def ids(**args):
        return {i["run_id"] for i in listed(world, setup.key, **args)["items"]}

    assert ids(workflow_id=other) == {second}
    assert ids(agent_id=setup.agent_id) == {str(turn)}
    assert ids(kind="agent") == {str(turn)} and ids(kind="workflow") == {first, second}
    assert ids(status="failed,queued") == {first, second, str(turn)} and ids(status="completed") == set()
    now = datetime.now(timezone.utc)
    assert ids(created_after=(now - timedelta(hours=1)).isoformat()) == {first, second, str(turn)}
    assert ids(created_before=(now - timedelta(hours=1)).isoformat()) == set()
    assert listed(world, setup.key, kind="agent")["items"][0]["name"] == "Helper"
    for bad in ({"created_after": "yesterday"}, {"workflow_id": "x"}, {"cursor": "nonsense"}):
        assert world.call(setup.key, "run.list", bad).error["code"] == "invalid", bad


def test_run_list_pages_with_a_cursor_and_caps_the_limit(world, setup):  # noqa: F811
    started = [start(world, setup.manage, setup.workflow_id) for _ in range(3)]
    first = listed(world, setup.key, limit=2)
    assert len(first["items"]) == 2 and first["next_cursor"]
    rest = listed(world, setup.key, limit=2, cursor=first["next_cursor"])
    assert [i["run_id"] for i in first["items"] + rest["items"]] == started[::-1] and rest["next_cursor"] is None
    assert len(listed(world, setup.key, limit=5000)["items"]) == 3


def test_a_full_page_of_long_errors_stays_inside_the_result_bound(world, setup):  # noqa: F811
    runs, _ = stores(world)
    for _ in range(100):
        rid = uuid.uuid4()
        runs.create_run(setup.tenant, uuid.UUID(setup.agent_id), 1, "hi", rid)
        assert runs.finish_with_end(setup.tenant, rid, "failed", error="錯" * 5000)
    answer = listed(world, setup.key, limit=100)
    assert len(answer["items"]) == 100 and all(len(i["error"]) <= 161 for i in answer["items"])


def test_run_list_lists_the_child_runs_of_a_run(world, setup):  # noqa: F811
    parent = start(world, setup.manage, setup.workflow_id)
    runs, _ = stores(world)
    child = uuid.uuid4()
    runs.create_child_agent_run(setup.tenant, setup.agent_id, 1, "p", child, parent, "ask")
    assert [i["run_id"] for i in listed(world, setup.key)["items"]] == [parent]
    items = listed(world, setup.key, parent_run_id=parent)["items"]
    assert [(i["run_id"], i["parent_step_id"]) for i in items] == [(str(child), "ask")]


# -- allowlists and tenants --------------------------------------------------------------------------------------------


def test_a_restricted_key_and_another_tenant_see_nothing_of_the_run(world, setup):  # noqa: F811
    other = world.publish_workflow(setup.headers, setup.agent_id)
    mine = start(world, setup.manage, other)
    hidden = start(world, setup.manage, setup.workflow_id)
    fail_run(world, setup.tenant, hidden)
    limited = world.make_key(setup.headers, workflow_ids=[other])
    assert [i["run_id"] for i in listed(world, limited)["items"]] == [mine]
    assert listed(world, limited, status="failed")["items"] == []
    assert world.call(limited, "run.list", {"workflow_id": setup.workflow_id}).error["code"] == "not_found"
    assert world.call(limited, "run.list", {"agent_id": setup.agent_id}).error["code"] == "not_found"
    assert world.call(limited, "run.list", {"parent_run_id": hidden}).error["code"] == "not_found"
    read(world, limited, mine)

    _, elsewhere = world.tenant_of()
    stranger = world.make_key(elsewhere)
    assert listed(world, stranger)["items"] == []
    unknown = str(uuid.uuid4())
    for tool in ("run.events", "run.logs"):
        for key, run_id in ((limited, hidden), (stranger, hidden), (setup.key, unknown)):
            refused = world.call(key, tool, {"run_id": run_id})
            assert refused.is_error and refused.error == {"code": "not_found", "message": "Run not found"}, (tool, run_id)


def test_a_restricted_key_does_not_find_runs_of_no_agent_or_workflow(world, setup):  # noqa: F811
    runs, _ = stores(world)
    console = uuid.uuid4()
    runs.create_tool_run(setup.tenant, "web.search", '{"q": "x"}', console)
    mine = start(world, setup.manage, setup.workflow_id)
    limited = world.make_key(setup.headers, workflow_ids=[setup.workflow_id])
    assert {i["run_id"] for i in listed(world, setup.key)["items"]} == {mine, str(console)}
    assert [i["run_id"] for i in listed(world, limited)["items"]] == [mine]
    assert listed(world, limited, kind="tool")["items"] == []
    assert listed(world, setup.key, kind="tool")["items"][0]["name"] == "web.search"
    for tool in ("run.events", "run.logs"):
        refused = world.call(limited, tool, {"run_id": str(console)})
        assert refused.is_error and refused.error["code"] == "not_found", tool
    read(world, setup.key, str(console))


# -- run.events --------------------------------------------------------------------------------------------------------


def test_run_events_say_which_step_failed_with_what_input(world, setup):  # noqa: F811
    run_id = start(world, setup.manage, setup.workflow_id)
    child = fail_run(world, setup.tenant, run_id, step_input={"p": "the question"})
    answer = read(world, setup.key, run_id)
    run = answer["run"]
    assert (run["run_id"], run["status"], run["name"]) == (run_id, "failed", "Echo flow")
    assert run["error"] == "tool exploded" and "why" in json.dumps(run["input"])
    assert [e["type"] for e in answer["events"]] == ["run_started", "step_started", "step_failed", "run_failed"]
    started, failed = answer["events"][1], answer["events"][2]
    assert (started["step_id"], started["step_type"], started["status"]) == ("ask", "agent", "started")
    assert started["input"] == {"p": "the question"} and started["child_run_id"] == child and started["at"]
    assert (failed["status"], failed["error"], failed["error_code"]) == ("failed", "tool exploded", "tool_failed")
    assert (failed["step_type"], failed["started_at"]) == ("agent", started["at"])
    assert failed["input"] == {"p": "the question"} and failed["child_run_id"] == child
    assert answer["child_run_ids"] == [child] and answer["next_cursor"] is None and answer["truncated"] is False


def test_failures_only_keeps_the_failed_step_with_its_input(world, setup):  # noqa: F811
    run_id = start(world, setup.manage, setup.workflow_id)
    fail_run(world, setup.tenant, run_id, step_input={"p": "the question"})
    answer = read(world, setup.key, run_id, failures_only=True)
    assert [e["type"] for e in answer["events"]] == ["step_failed", "run_failed"]
    assert answer["events"][0]["input"] == {"p": "the question"} and answer["events"][0]["step_type"] == "agent"


def test_run_events_pages_with_a_cursor_and_sends_the_run_input_once(world, setup):  # noqa: F811
    run_id = start(world, setup.manage, setup.workflow_id)
    fail_run(world, setup.tenant, run_id)
    first = read(world, setup.key, run_id, limit=3)
    assert len(first["events"]) == 3 and first["next_cursor"]
    rest = read(world, setup.key, run_id, limit=3, cursor=first["next_cursor"])
    assert [e["type"] for e in rest["events"]] == ["run_failed"] and rest["next_cursor"] is None
    assert "input" in first["run"] and "input" not in rest["run"]
    assert world.call(setup.key, "run.events", {"run_id": run_id, "cursor": "abc"}).error["code"] == "invalid"


def test_long_fields_are_cut_and_said_so_and_a_page_has_a_size_cap(world, setup):  # noqa: F811
    run_id = start(world, setup.manage, setup.workflow_id)
    _, events = stores(world)
    for n in range(60):
        events.append(setup.tenant, uuid.UUID(run_id), f"step:s{n}:completed", "step_completed",
                      {"step_id": f"s{n}", "output": "字" * 20_000})
    answer = read(world, setup.key, run_id, limit=100)
    assert answer["truncated"] is True and "output" in answer["events"][0]["truncated"]
    assert len(answer["events"][0]["output"]) == 4000
    assert 0 < len(answer["events"]) < 60 and answer["next_cursor"]  # the page stopped at the size cap
    assert len(json.dumps(answer)) <= 256 * 1024
    seen = [e["seq"] for e in answer["events"]]
    while answer["next_cursor"]:
        answer = read(world, setup.key, run_id, limit=100, cursor=answer["next_cursor"])
        seen += [e["seq"] for e in answer["events"]]
    assert len(seen) == 60 == len(set(seen))


def test_run_events_of_an_agent_run_show_its_tool_calls(world, setup):  # noqa: F811
    runs, events = stores(world)
    rid = uuid.uuid4()
    runs.create_run(setup.tenant, uuid.UUID(setup.agent_id), 1, "hi", rid)
    events.append(setup.tenant, rid, "model:0:final", "model_message",
                  {"model_request": 0, "text": "calling", "message": {"parts": ["duplicate of the text"]}})
    events.append(setup.tenant, rid, "tool:c1:call", "tool_call",
                  {"tool_call_id": "c1", "tool_name": "web.fetch", "args": {"url": "https://example.test"}})
    events.append(setup.tenant, rid, "tool:c1:result", "tool_result",
                  {"tool_call_id": "c1", "tool_name": "web.fetch", "status": "error", "content": "HTTP 503"})
    message, call, result = read(world, setup.key, str(rid))["events"]
    assert message["output"] == "calling" and "duplicate" not in json.dumps(message)
    assert (call["tool_name"], call["input"]) == ("web.fetch", {"url": "https://example.test"})
    assert (result["status"], result["output"]) == ("error", "HTTP 503")


def test_no_secret_reference_or_credential_comes_back(world, setup):  # noqa: F811
    run_id = start(world, setup.manage, setup.workflow_id, q=f"use {REFERENCE}")
    leaky = {
        "headers": {"Authorization": HEADER_VALUE, "x-trace": REFERENCE},
        "api_key": HEADER_VALUE,
        "body": json.dumps({"password": HEADER_VALUE, "padding": "x" * 10_000}),  # masked before it is cut
        "note": BEARER,
    }
    fail_run(world, setup.tenant, run_id, step_input=leaky, error=f"401 using {REFERENCE} and {BEARER}")
    for answer in (
        read(world, setup.key, run_id), read(world, setup.key, run_id, failures_only=True),
        listed(world, setup.key),
    ):
        said = json.dumps(answer)
        for secret in (REFERENCE, HEADER_VALUE, "not-a-real-bearer-value"):
            assert secret not in said, secret
        assert "[REDACTED]" in said


# -- workflow.run.result and the run report resource -------------------------------------------------------------------


def report_resource(world, key, run_id: str) -> dict:  # noqa: F811
    async def go():
        async with world.session(key) as client:
            return json.loads((await client.read_resource(f"pydanticos://runs/{run_id}/report"))[0].text)

    return asyncio.run(go())


def result_and_report(world, key, run_id: str) -> tuple[dict, dict]:  # noqa: F811
    got = world.call(key, "workflow.run.result", {"run_id": run_id})
    assert not got.is_error, got.data
    return got.data, report_resource(world, key, run_id)


def test_run_result_and_report_mask_input_output_and_error_for_every_key(world, setup):  # noqa: F811
    echoed = json.dumps({
        "headers": {"Authorization": HEADER_VALUE, "x-trace": REFERENCE},
        "body": json.dumps({"password": "not-a-real-password", "user": "someone"}),
        "note": BEARER,
    })
    run_id = start(world, setup.manage, setup.workflow_id, q=echoed)
    runs, _ = stores(world)
    assert runs.finish_with_end(setup.tenant, uuid.UUID(run_id), "failed", output=echoed,
                                error=f"401 using {REFERENCE} and {BEARER}")
    connected = ApiKeyStore(world.app.state.database_engine).create(  # what an OAuth connection holds
        setup.tenant, name="chat", created_by="test", scopes=["mcp", "architect"]
    ).key
    for key in (setup.key, connected):
        for report in result_and_report(world, key, run_id):
            said = json.dumps(report)
            for secret in (REFERENCE, HEADER_VALUE, "not-a-real-bearer-value", "not-a-real-password"):
                assert secret not in said, secret
            for field in ("input", "output", "error"):
                assert "[REDACTED]" in report[field], field
            output = json.loads(report["output"])  # still the JSON text it was, with the rest kept
            assert output["headers"]["Authorization"] == "[REDACTED]"
            assert json.loads(output["body"]) == {"password": "[REDACTED]", "user": "someone"}
            assert report["input_truncated"] is False and report["output_truncated"] is False
            assert (report["run_id"], report["status"]) == (run_id, "failed")


def test_run_result_and_report_mask_before_they_cut(world, setup):  # noqa: F811
    run_id = start(world, setup.manage, setup.workflow_id)
    runs, _ = stores(world)
    # Cut JSON no longer parses, so a password masked only after the cut would come back.
    long = json.dumps({"password": "not-a-real-password", "padding": "x" * 40_000})
    assert runs.finish_with_end(setup.tenant, uuid.UUID(run_id), "completed", output=long)
    for report in result_and_report(world, setup.key, run_id):
        assert report["output_truncated"] is True and len(report["output"].encode()) == 32 * 1024
        assert report["output"].startswith('{"password": "[REDACTED]"') and "not-a-real" not in report["output"]


def test_the_report_masks_a_structured_output(world, setup):  # noqa: F811
    runs, _ = stores(world)
    rid = uuid.uuid4()
    runs.create_run(setup.tenant, uuid.UUID(setup.agent_id), 1, f"use {REFERENCE}", rid)
    assert runs.finish_with_end(
        setup.tenant, rid, "completed", output_format="json",
        output=json.dumps({"password": "not-a-real-password", "note": BEARER, "count": 2}))
    report = report_resource(world, setup.key, str(rid))
    assert report["output_json"] == {"password": "[REDACTED]", "note": "Bearer [REDACTED]", "count": 2}
    assert report["input"] == "use [REDACTED]" and "not-a-real" not in json.dumps(report)
    assert report["error"] is None


# -- run.logs ----------------------------------------------------------------------------------------------------------


class FakeLoki:
    def __init__(self) -> None:
        self.entries: list[LokiEntry] = []
        self.calls: list[dict] = []
        self.error: Exception | None = None

    def query_range(self, query, *, start_ns, end_ns, limit, direction="backward"):
        self.calls.append({"query": query, "start_ns": start_ns, "end_ns": end_ns, "limit": limit, "direction": direction})
        if self.error is not None:
            raise self.error
        return list(self.entries)


@pytest.fixture
def loki(world):  # noqa: F811
    fake = FakeLoki()
    world.app.dependency_overrides[get_log_source] = lambda: fake
    return fake


def entry(tenant: str, run_id: str, seconds: int, line: str) -> LokiEntry:
    return LokiEntry(
        ts_ns=(1_700_000_000 + seconds) * 1_000_000_000, line=line,
        labels={"eap_tenant_id": tenant, "eap_run_id": run_id, "severity_text": "ERROR", "service_name": "eap-worker"},
    )


def test_run_logs_returns_bounded_masked_lines_of_one_run(world, setup, loki):  # noqa: F811
    run_id = start(world, setup.manage, setup.workflow_id)
    loki.entries = [
        entry(setup.tenant, run_id, 1, f"first {REFERENCE} {BEARER}"),
        entry(setup.tenant, run_id, 2, "second " + "y" * 5000),
        entry("someone-else", run_id, 3, "not ours"),
    ]
    got = world.call(setup.key, "run.logs", {"run_id": run_id, "limit": 5000, "level": "error"})
    assert not got.is_error, got.data
    lines = got.data["lines"]
    assert [line["message"][:5] for line in lines] == ["secon", "first"] and lines[0]["level"] == "error"
    assert len(lines[0]["message"]) == 1000 and got.data["truncated"] is True
    said = json.dumps(got.data)
    assert REFERENCE not in said and "not-a-real-bearer-value" not in said and "not ours" not in said
    assert loki.calls[-1]["limit"] == 200 and loki.calls[-1]["direction"] == "backward"
    assert f'eap_run_id="{run_id}"' in loki.calls[-1]["query"] and "severity_number >= 17" in loki.calls[-1]["query"]

    oldest = world.call(setup.key, "run.logs", {"run_id": run_id, "oldest_first": True}).data
    assert [line["message"][:5] for line in oldest["lines"]] == ["first", "secon"]
    assert loki.calls[-1]["direction"] == "forward"


def test_run_logs_search_the_window_in_which_an_old_run_ran(world, setup, loki):  # noqa: F811
    run_id = start(world, setup.manage, setup.workflow_id)
    world.sql("UPDATE runs SET created_at = now() - interval '30 days', finished_at = now() - interval '29 days',"
              " status = 'failed' WHERE id = :i", i=run_id)
    assert not world.call(setup.key, "run.logs", {"run_id": run_id}).is_error
    now_ns = datetime.now(timezone.utc).timestamp() * 1e9
    assert (now_ns - loki.calls[-1]["end_ns"]) / 1e9 / 86_400 > 28


def test_run_logs_says_when_log_search_is_off_or_down(world, setup, loki):  # noqa: F811
    run_id = start(world, setup.manage, setup.workflow_id)
    loki.error = LokiUnavailable("down")
    assert world.call(setup.key, "run.logs", {"run_id": run_id}).error["code"] == "unavailable"
    world.app.dependency_overrides[get_log_source] = lambda: None
    refused = world.call(setup.key, "run.logs", {"run_id": run_id})
    assert refused.error == {"code": "unavailable", "message": "Log search is not configured"}
