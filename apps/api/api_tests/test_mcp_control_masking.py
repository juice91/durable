"""No secret reference or credential comes back from an MCP control answer that carries run input, output or error, tool
arguments or model text (docs/mcp-control.md, "Masking"), for a connected chat product's key and an `mcp` key alike.
What is stored, and what the REST API shows Studio, stays as it was. `run.events`, `run.logs`, the run report, shared
memory and the import resolution are covered beside their own tests."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from eap_db.testing import delete_tenant_rows
from eap_kb_sources.fake import FakeCatalogAdapter
from eap_kb_sources.registry import register_adapter
from eap_run_store import AgentMessageStore, ApiKeyStore, EventLog, RunStore
from eap_run_store.evals import CaseResultWrite, EvalStore
from eap_run_store.kb_sources import SyncStore

from eap_api.launcher import DBOSRunLauncher, LauncherSettings, get_run_launcher
from eap_api.services.approvals import ASK_PARENT_TOOL_NAME

from .mcp_control_helpers import McpFake, secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg

pytestmark = requires_pg

# Obviously fake, in the shapes the platform masks.
REFERENCE = "secret:billing-token"
PASSWORD = "not-a-real-password"
BEARER_VALUE = "not-a-real-bearer-value"
BEARER = f"Bearer {BEARER_VALUE}"
LEAKY_TEXT = f"401 using {REFERENCE} and {BEARER}"
LEAKY_JSON = json.dumps({"password": PASSWORD, "header": BEARER, "ref": REFERENCE})
LEAKY_ARGS = {"url": "https://example.test", "password": PASSWORD, "headers": {"Authorization": BEARER}, "n": REFERENCE}


def nested(padding: int) -> str:
    """One line of JSON whose credential only a parse finds: cut first and masked after, it would come through."""
    return json.dumps({"credentials": {"value": PASSWORD}, "padding": "x" * padding})


def assert_masked(answer) -> None:
    said = json.dumps(answer)
    for secret in (REFERENCE, PASSWORD, BEARER_VALUE):
        assert secret not in said, secret
    assert "[REDACTED]" in said


class Worker(McpFake):
    """A launcher whose `on_run(tenant, run_id)` plays the worker's part as soon as a run is handed over."""

    on_run = None

    def enqueue(self, options, *args):
        handle = super().enqueue(options, *args)
        if self.on_run is not None:
            self.on_run(args[1], uuid.UUID(args[0]))
        return handle


@pytest.fixture
def setup(world):  # noqa: F811
    tenant, headers = world.tenant_of()
    engine = world.app.state.database_engine
    fake = Worker()
    world.app.dependency_overrides[get_run_launcher] = lambda: DBOSRunLauncher(
        LauncherSettings("postgresql://unused/x", "dbos", "m1-test"), client=fake
    )
    connected = ApiKeyStore(engine).create(tenant, name="chat", created_by="test", scopes=["mcp", "architect"]).key
    agent_id = world.publish_agent(headers)
    world.sql("UPDATE agents SET builtin = true, slug = 'architect' WHERE id = :i", i=agent_id)
    yield SimpleNamespace(
        tenant=tenant, headers=headers, agent_id=agent_id, worker=fake, connected=connected,
        key=world.make_key(headers), manage=world.make_key(headers, scopes=["manage"]),
        runs=RunStore(engine), events=EventLog(engine), engine=engine,
    )
    with engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "eval_case_results", "eval_suites", "agent_messages", "agent_links")


def call(world, key, tool: str, args: dict | None = None) -> dict:  # noqa: F811
    got = world.call(key, tool, args or {})
    assert not got.is_error, got.data
    return got.data


def rest(world, setup, path: str) -> dict:  # noqa: F811
    with world.rest() as c:
        got = c.get(path, headers=setup.headers)
    assert got.status_code == 200, got.text
    return got.json()


def in_an_hour() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()


def ends_with(setup, status: str, output: str | None = None, error: str | None = None):
    def on_run(tenant, run_id):
        setup.runs.mark_running(tenant, run_id)
        assert setup.runs.finish_with_end(tenant, run_id, status, output, error)

    return on_run


def waits_for_a_tool(setup, args: dict):
    def on_run(tenant, run_id):
        setup.runs.mark_running(tenant, run_id)
        setup.events.append_approval_waiting(tenant, run_id, "tool", "call_1", {
            "tool_call_id": "call_1", "tool_name": "http.request", "args": args, "summary": LEAKY_TEXT,
            "workflow_id": str(run_id), "deadline": in_an_hour(),
        })

    return on_run


def chat(world, key, setup, **args) -> dict:  # noqa: F811
    return call(world, key, "agent.chat", {"agent_id": setup.agent_id, "message": "hi", "wait_seconds": 10, **args})


def test_agent_chat_masks_the_reply_it_returns_and_nothing_stored(world, setup):  # noqa: F811
    setup.worker.on_run = ends_with(setup, "completed", output=LEAKY_JSON)
    for key in (setup.connected, setup.manage):
        answer = chat(world, key, setup)
        assert_masked(answer)
        assert set(json.loads(answer["text"])) == {"password", "header", "ref"} and answer["text_truncated"] is False
        stored = world.sql("SELECT output FROM runs WHERE id = :i", i=answer["run_id"])[0][0]
        assert stored == LEAKY_JSON and rest(world, setup, f"/runs/{answer['run_id']}")["output"] == LEAKY_JSON


def test_agent_chat_masks_before_it_cuts_and_masks_the_error(world, setup):  # noqa: F811
    setup.worker.on_run = ends_with(setup, "completed", output=nested(40_000))
    long = chat(world, setup.connected, setup)
    assert_masked(long)
    assert long["text_truncated"] is True
    setup.worker.on_run = ends_with(setup, "failed", error=LEAKY_TEXT)
    failed = chat(world, setup.connected, setup)
    assert_masked(failed)
    assert failed["status"] == "failed" and failed["error"].startswith("401 using")


def test_agent_chat_masks_the_arguments_of_a_pending_approval(world, setup):  # noqa: F811
    setup.worker.on_run = waits_for_a_tool(setup, LEAKY_ARGS)
    answer = chat(world, setup.connected, setup)
    assert_masked(answer)
    (pending,) = answer["pending_approvals"]
    assert pending["approval_key"] == "call_1" and pending["args"]["url"] == "https://example.test"
    inbox = rest(world, setup, "/approvals")["items"]
    assert inbox[0]["args"] == LEAKY_ARGS  # Studio's card is as it was


def test_workflow_run_get_and_wait_mask_the_error(world, setup):  # noqa: F811
    workflow_id = world.publish_workflow(setup.headers, setup.agent_id)
    for error in (LEAKY_TEXT, nested(10)):
        setup.worker.on_run = ends_with(setup, "failed", error=error)
        run_id = call(world, setup.manage, "workflow.run.start", {"workflow_id": workflow_id, "input": {"q": "x"}})["run_id"]
        for tool in ("workflow.run.get", "workflow.run.wait"):
            for key in (setup.connected, setup.key):
                answer = call(world, key, tool, {"run_id": run_id})
                assert_masked(answer)
                assert answer["status"] == "failed" and answer["run_id"] == run_id


def test_run_list_masks_the_whole_error_before_it_takes_the_first_line(world, setup):  # noqa: F811
    setup.worker.on_run = ends_with(setup, "failed", error='{"credentials": {"value": "%s"},\n "code": 1}' % PASSWORD)
    chat(world, setup.connected, setup)
    assert_masked(call(world, setup.connected, "run.list"))


def test_system_context_masks_recent_failures_before_they_are_cut(world, setup):  # noqa: F811
    setup.worker.on_run = ends_with(setup, "failed", error=nested(300))
    chat(world, setup.connected, setup)
    assert_masked(call(world, setup.connected, "system.context"))


def test_approvals_list_masks_prompt_arguments_and_answers_and_keeps_the_schema(world, setup):  # noqa: F811
    workflow_id = world.publish_workflow(setup.headers, setup.agent_id)
    run_id = call(world, setup.manage, "workflow.run.start", {"workflow_id": workflow_id, "input": {"q": "x"}})["run_id"]
    schema = {"type": "object", "properties": {"password": {"type": "string"}}}
    setup.events.append_approval_waiting(setup.tenant, uuid.UUID(run_id), "step", "form", {
        "step_id": "form", "prompt": LEAKY_TEXT, "resume_schema": schema, "workflow_id": run_id,
        "deadline": in_an_hour(),
    })
    setup.worker.on_run = waits_for_a_tool(setup, LEAKY_ARGS)
    chat(world, setup.connected, setup)

    pending = call(world, setup.connected, "approvals.list")["items"]
    assert_masked(pending)
    by_kind = {i["kind"]: i for i in pending}
    assert by_kind["step"]["resume_schema"] == schema  # a schema names fields; it holds no value
    assert by_kind["tool"]["args"]["url"] == "https://example.test" and by_kind["tool"]["summary"]

    with world.rest() as c:
        done = c.post(f"/workflows/runs/{run_id}/steps/form/resume", headers=setup.headers,
                      json={"data": {"password": PASSWORD}, "comment": LEAKY_TEXT})
    assert done.status_code == 200, done.text
    (decided,) = call(world, setup.key, "approvals.list", {"status": "decided"})["items"]
    assert_masked(decided)
    assert set(decided["resume_data"]) == {"password"} and decided["comment"].startswith("401 using")
    assert rest(world, setup, "/approvals?status=decided")["items"][0]["prompt"] == LEAKY_TEXT


def test_a_childs_question_and_its_task_are_masked_in_the_inbox_and_the_messages(world, setup):  # noqa: F811
    messages = AgentMessageStore(setup.engine)
    parent, child = uuid.uuid4(), uuid.uuid4()
    task = nested(5_000)  # longer than the task the card shows
    setup.runs.create_run(setup.tenant, uuid.UUID(setup.agent_id), 1, "supervise", parent)
    setup.runs.create_child_agent_run(setup.tenant, setup.agent_id, 1, task, child, parent, "call_1")
    messages.link_child(setup.tenant, str(parent), str(child), setup.agent_id)
    messages.send(setup.tenant, sender_run_id=str(parent), tool_call_id="c1", child_run_id=str(child), body=LEAKY_JSON)
    asked = messages.ask(setup.tenant, run_id=str(child), tool_call_id="q1", question=LEAKY_TEXT, needs_person=True,
                         reply_timeout=timedelta(hours=1))
    assert asked["ok"], asked
    setup.events.append_approval_waiting(setup.tenant, child, "tool", "q1", {
        "tool_call_id": "q1", "tool_name": ASK_PARENT_TOOL_NAME, "args": {"question": LEAKY_TEXT},
        "workflow_id": str(child), "deadline": in_an_hour(),
    })

    (card,) = call(world, setup.connected, "approvals.list")["items"]
    assert_masked(card)
    assert card["asked_by"]["child_run_id"] == str(child) and card["asked_by"]["task"]
    history = call(world, setup.connected, "run.messages", {"run_id": str(child)})
    assert_masked(history)
    assert {m["kind"] for m in history["items"]} == {"send", "question"}
    assert LEAKY_JSON in [m["body"] for m in rest(world, setup, f"/runs/{child}/messages")["items"]]


def test_eval_run_get_masks_outputs_reasons_and_errors_and_keeps_the_evaluator_names(world, setup):  # noqa: F811
    suite = call(world, setup.manage, "eval.suite.create", {"name": "Smoke", "agent_id": setup.agent_id})
    case = call(world, setup.manage, "eval.case.add", {"suite_id": suite["id"], "name": "c1", "input": "hello"})
    run_id = call(world, setup.manage, "eval.run.start", {"suite_id": suite["id"]})["run_id"]
    setup.runs.mark_running(setup.tenant, uuid.UUID(run_id))
    EvalStore(setup.engine).record_case_result(setup.tenant, run_id, CaseResultWrite(
        case_id=case["id"], case_name="c1", position=case["position"], status="failed", output=LEAKY_JSON,
        # Evaluator names are the author's: one that reads like a credential field keeps its result's shape.
        assertions={"token_check": {"value": False, "reason": LEAKY_TEXT}},
        scores={"max_tokens": {"value": 0.5, "reason": LEAKY_TEXT}},
        labels={"tone": {"value": REFERENCE, "reason": None}},
        evaluator_failures=[{"name": "judge", "kind": "llm_judge", "error_type": "E", "error": LEAKY_TEXT}],
    ))
    assert setup.runs.finish_with_end(setup.tenant, uuid.UUID(run_id), "failed", None, LEAKY_TEXT)

    for key in (setup.connected, setup.key):
        answer = call(world, key, "eval.run.get", {"run_id": run_id, "results_limit": 10})
        assert_masked(answer)
        (result,) = answer["results"]
        assert result["assertions"]["token_check"]["value"] is False
        assert result["scores"]["max_tokens"]["value"] == 0.5
        assert answer["aggregates"]["scores_avg"] == {"max_tokens": 0.5}


def test_workflow_schedule_list_masks_input_and_errors(world, setup):  # noqa: F811
    workflow_id = world.publish_workflow(setup.headers, setup.agent_id)
    made = call(world, setup.manage, "workflow.schedule.set",
                {"workflow_id": workflow_id, "name": "nightly", "cron": "0 3 * * *", "input": {"q": "x"}})
    world.sql("UPDATE workflow_schedules SET input = CAST(:i AS jsonb), last_error = :e WHERE id = :s",
              i=json.dumps({"q": LEAKY_TEXT, "password": PASSWORD}), e=LEAKY_TEXT, s=made["id"])
    run_id = call(world, setup.manage, "workflow.run.start", {"workflow_id": workflow_id, "input": {"q": "x"}})["run_id"]
    world.sql("UPDATE runs SET schedule_id = :s, status = 'completed', output = :o WHERE id = :r",
              s=made["id"], o=json.dumps({"status": REFERENCE}), r=run_id)

    for args in ({}, {"workflow_id": workflow_id}):
        listed = call(world, setup.connected, "workflow.schedule.list", args)
        assert_masked(listed)
        (item,) = listed["items"]
        assert set(item["input"]) == {"q", "password"} and item["last_run_id"] == run_id


def test_kb_source_syncs_mask_their_errors(world, setup, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_ALLOWED_EMBEDDING_MODELS", "test:*")
    register_adapter("product_catalog", "fake", lambda: FakeCatalogAdapter())
    kb = call(world, setup.manage, "kb.create", {"name": "docs", "embedding_model": "test:hash"})
    connection = call(world, setup.manage, "settings.connection.create", {
        "name": "vendor", "config": {"provider": "fake"}, "kind": "api_token", "base_url": "https://example.com",
        "credential_refs": {"token": "secret:vendor-token"}})
    source = call(world, setup.manage, "kb.source.create", {
        "kb_id": kb["id"], "connection_id": connection["id"], "name": "parts", "provider": "fake",
        "kind": "product_catalog", "config": {}})
    ids = {"kb_id": kb["id"], "source_id": source["id"]}
    run_id = call(world, setup.manage, "kb.source.sync", {**ids, "mode": "full"})["run_id"]
    assert SyncStore(setup.engine).finish(
        setup.tenant, run_id, "failed", counters={"listed": 1}, completed_at=datetime.now(timezone.utc),
        bounded_errors=[{"external_id": "p1", "error": LEAKY_TEXT, "headers": {"authorization": BEARER}}])

    answer = call(world, setup.connected, "kb.source.syncs", ids)
    assert_masked(answer)
    (sync,) = answer["items"]
    assert sync["counters"] == {"listed": 1} and sync["errors"][0]["external_id"] == "p1"


def test_link_resolve_masks_a_conversations_title(world, setup):  # noqa: F811
    with world.rest() as c:
        made = c.post(f"/agents/{setup.agent_id}/conversations", json={"title": LEAKY_TEXT}, headers=setup.headers)
    assert made.status_code == 201, made.text
    path = f"/agents/{setup.agent_id}/chat/{made.json()['id']}"
    answer = call(world, setup.connected, "link.resolve", {"url": path})
    assert_masked(answer)
    assert answer["kind"] == "agent_conversation"


def test_mcp_server_list_masks_a_credential_in_a_servers_url(world, setup):  # noqa: F811
    url = f"https://mcp.example.com/mcp?api_key={PASSWORD}"
    with world.rest() as c:
        made = c.post("/mcp-servers", json={"name": "vendor", "url": url}, headers=setup.headers)
    assert made.status_code == 201, made.text
    answer = call(world, setup.connected, "mcp.server.list")
    assert_masked(answer)
    assert answer["items"][0]["url"].startswith("https://mcp.example.com/mcp?api_key=")


# ------------------------------------------------------------------------------ a masked value is never written back


def refused_mask(world, key, tool: str, args: dict, field: str) -> None:  # noqa: F811
    got = world.call(key, tool, args)
    assert got.is_error and got.error["code"] == "mask_in_input", got.data
    assert got.error["message"].startswith(f"{field} contains ") and "leave the field out" in got.error["message"]


def test_a_schedules_masked_input_is_not_written_back(world, setup):  # noqa: F811
    workflow_id = world.publish_workflow(setup.headers, setup.agent_id)
    made = call(world, setup.manage, "workflow.schedule.set",
                {"workflow_id": workflow_id, "name": "nightly", "cron": "0 3 * * *", "input": {"q": "x"}})
    real = {"q": REFERENCE}  # within the workflow's input schema, which a later change checks again
    world.sql("UPDATE workflow_schedules SET input = CAST(:i AS jsonb) WHERE id = :s", i=json.dumps(real), s=made["id"])
    (read,) = call(world, setup.manage, "workflow.schedule.list", {"workflow_id": workflow_id})["items"]

    def stored() -> list:
        rows = world.sql("SELECT name, cron, input FROM workflow_schedules WHERE tenant_id = :t", t=setup.tenant)
        return [(r.name, r.cron, r.input) for r in rows]

    change = {"workflow_id": workflow_id, "schedule_id": made["id"], "cron": "0 4 * * *"}
    refused_mask(world, setup.manage, "workflow.schedule.set", {**change, "input": read["input"]}, "input")
    refused_mask(world, setup.manage, "workflow.schedule.set",
                 {"workflow_id": workflow_id, "name": "copy", "cron": "0 4 * * *", "input": read["input"]}, "input")
    assert stored() == [("nightly", "0 3 * * *", real)]
    call(world, setup.manage, "workflow.schedule.set", change)  # without `input`, as the message says
    assert stored() == [("nightly", "0 4 * * *", real)]


def test_a_run_is_not_started_with_a_masked_input(world, setup):  # noqa: F811
    workflow_id = world.publish_workflow(setup.headers, setup.agent_id)
    for value in ({"q": "[REDACTED]"}, {"q": "x", "more": [{"k": "<REDACTED>"}]}):
        refused_mask(world, setup.manage, "workflow.run.start", {"workflow_id": workflow_id, "input": value}, "input")
    assert world.sql("SELECT count(*) FROM runs WHERE tenant_id = :t", t=setup.tenant)[0][0] == 0


def test_a_masked_answer_does_not_resume_an_input_step(world, setup):  # noqa: F811
    workflow_id = world.publish_workflow(setup.headers, setup.agent_id)
    decider = world.make_key(setup.headers, scopes=["manage", "approvals:own"])  # decides the runs it started
    run_id = call(world, decider, "workflow.run.start", {"workflow_id": workflow_id, "input": {"q": "x"}})["run_id"]
    setup.events.append_approval_waiting(setup.tenant, uuid.UUID(run_id), "step", "form", {
        "step_id": "form", "prompt": "Password?", "workflow_id": run_id, "deadline": in_an_hour(),
        "resume_schema": {"type": "object", "properties": {"password": {"type": "string"}}},
    })
    answer = {"run_id": run_id, "kind": "step", "key": "form", "decision": "approve"}
    refused_mask(world, decider, "approvals.decide",
                 {**answer, "resume_data": {"password": "[REDACTED]"}}, "resume_data")
    (pending,) = call(world, decider, "approvals.list")["items"]
    assert pending["approval_key"] == "form"
    call(world, decider, "approvals.decide", {**answer, "resume_data": {"password": PASSWORD}})


@pytest.mark.parametrize("field, value", [
    ("input", "log in with [REDACTED]"), ("expected_output", {"token": "<REDACTED>"}), ("metadata", {"from": "[REDACTED]"}),
])
def test_a_test_case_is_not_made_from_a_masked_value(world, setup, field, value):  # noqa: F811
    suite = call(world, setup.manage, "eval.suite.create", {"name": "Smoke", "agent_id": setup.agent_id})
    args = {"suite_id": suite["id"], "name": "c1", "input": "hello"}
    refused_mask(world, setup.manage, "eval.case.add", {**args, field: value}, field)
    assert call(world, setup.key, "eval.suite.get", {"suite_id": suite["id"]})["case_count"] == 0


def test_appended_messages_are_masked_in_the_run_report_and_not_listed(world, setup):  # noqa: F811
    """An AG-UI append is a turn like any other to a reader of its text, and not a run to a reader of lists."""
    messages = [{"id": "m1", "role": "user", "content": LEAKY_TEXT}, {"id": "m2", "role": "assistant", "content": LEAKY_JSON}]
    with world.rest() as c:
        r = c.post(
            f"/ag-ui/agents/{setup.agent_id}/threads/voice/messages",
            json={"appendId": "a1", "source": "voice", "messages": messages}, headers=setup.headers,
        )
        assert r.status_code == 201, r.text
    (run_id,) = [row[0] for row in world.sql("SELECT id FROM runs WHERE tenant_id = :t", t=setup.tenant)]

    async def report(key: str):
        async with world.session(key) as client:
            return json.loads((await client.read_resource(f"pydanticos://runs/{run_id}/report"))[0].text)

    for key in (setup.key, setup.connected):
        said = asyncio.run(report(key))
        assert said["input"] and said["output"]
        assert_masked(said)
        assert call(world, key, "run.list")["items"] == []
