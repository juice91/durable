"""A child run whose write has an unknown outcome ends the runs above it `needs_attention` too: the model that called
it gets no result it could act on, so it cannot send the write again (real worker, Postgres, a real local server that
reads the request and loses the answer)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx2
import pytest
from eap_db.testing import delete_tenant_rows
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from eap_run_store import CANCEL_EVENT_KEY
from eap_schemas.run_subscriptions import UNKNOWN_OUTCOME_MESSAGE
from eap_worker import http_tool, models
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, wait_for, wait_terminal
from worker_tests.lost_answer_server import CLOSE, SILENT, LostServer
from worker_tests.subscription_api import api  # noqa: F401 - fixture
from worker_tests.test_agent_messages import Team, Waiting, _cleanup, steps, tick
from worker_tests.test_agent_notices import Chat, notice_of
from worker_tests.test_agent_tools import ask, children, run_parent, supervisor_spec
from worker_tests.test_tool_approval import wait_waiting
from worker_tests.workflow_run_helpers import (
    agent_spec,
    cleanup_definitions,
    enqueue_workflow_run,
    publish_agent,
    publish_workflow,
)

HOST = "https://hooks.example.com"


@pytest.fixture(autouse=True)
def _env(mcp_env, monkeypatch, worker, tenant):
    worker.__dict__.pop("allowed_tools", None)
    yield
    worker.__dict__.pop("allowed_tools", None)
    cleanup_definitions(worker.engine, tenant)


@pytest.fixture
def server(monkeypatch, worker):
    """The server behind `hooks.example.com`: `/lost` closes without an answer, `/silent` never answers."""
    with LostServer(CLOSE, silent=SILENT) as server:
        class ToServer(httpx2.AsyncHTTPTransport):
            async def handle_async_request(self, request):
                request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=server.port)
                return await super().handle_async_request(request)

        monkeypatch.setattr(http_tool, "new_client",
                            lambda policy, timeout_s: httpx2.AsyncClient(transport=ToServer(), timeout=timeout_s))
        yield server


def post(path: str = "lost") -> str:
    """The input of a `test:mcp` agent that sends one POST to `path`."""
    return json.dumps({"tool": "http__request", "args": {"method": "POST", "url": f"{HOST}/{path}", "json": {"a": 1}}})


def poster(worker, tenant) -> str:
    return publish_agent(worker.engine, tenant, agent_spec("mcp", tools=("http.request",), name="Poster"))


def posting_workflow(worker, tenant, path: str = "lost") -> str:
    step = {"id": "post", "type": "tool", "tool_id": "http.request",
            "input": {"method": "POST", "url": f"{HOST}/{path}", "json": {"a": 1}}}
    spec = {"name": "Post", "input_schema": {"type": "object"}, "start": "post", "steps": [step]}
    return publish_workflow(worker.engine, tenant, spec)[0]


def boss(kind: str, worker, tenant, path: str = "lost", **ref: Any) -> tuple[dict[str, Any], str]:
    """(a supervisor spec with one child that posts, the input of one call of it)."""
    if kind == "agent":
        child = poster(worker, tenant)
        return supervisor_spec({"agent_id": child, "name": "post", **ref}), post(path)
    spec = {**supervisor_spec(), "workflow_tools": [
        {"workflow_id": posting_workflow(worker, tenant, path), "name": "post", **ref}
    ]}
    spec.pop("agent_tools")
    return spec, "go"


def only_child(worker, tenant, run_id) -> dict[str, Any]:
    (child,) = worker.run_store.list_runs(tenant, parent_run_id=run_id)
    return child


def assert_unknown(worker, tenant, run_id, tool: str, child_id: str) -> dict[str, Any]:
    run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
    assert run["status"] == "needs_attention", run
    assert run["error"].startswith("SideEffectOutcomeUnknown"), run["error"]
    assert tool in run["error"] and child_id in run["error"], run["error"]
    assert "hooks.example.com" not in run["error"] and "/lost" not in run["error"]
    (end,) = [d for _s, _k, t, d in event_rows(worker.engine, run_id) if t == "run_failed"]
    assert end["status"] == "needs_attention" and end["error_code"] == "side_effect_outcome_unknown", end
    assert end["child_run_id"] == child_id and end["tool_name"] == tool, end
    return run


def model_requests(worker, run_id) -> int:
    return sum(1 for _s, _k, t, _d in event_rows(worker.engine, run_id) if t == "model_message")


# ------------------------------------------------------------------------------- the child loses the answer


@pytest.mark.parametrize("kind", ["agent", "workflow"])
def test_the_caller_ends_needs_attention_and_the_model_cannot_call_again(worker, client, tenant, server, kind):
    spec, text = boss(kind, worker, tenant)
    run = run_parent(worker, client, tenant, spec, ask(("post", text), ("post", text)))
    child = only_child(worker, tenant, run["_id"])
    assert child["status"] == "needs_attention", child
    assert_unknown(worker, tenant, run["_id"], "post", child["id"])
    assert server.requests == [("POST", "/lost")]
    assert model_requests(worker, run["_id"]) == 1  # the model never saw the outcome
    events = [t for _s, _k, t, _d in event_rows(worker.engine, run["_id"])]
    assert f"{kind}_tool_completed" in events and "tool_result" not in events


def test_two_levels_up(worker, client, tenant, server):
    leaf = poster(worker, tenant)
    middle = publish_agent(
        worker.engine, tenant, supervisor_spec({"agent_id": leaf, "name": "post"}, name="Middle")
    )
    spec = supervisor_spec({"agent_id": middle, "name": "middle"})
    text = ask(("post", post()), ("post", post()))
    run = run_parent(worker, client, tenant, spec, ask(("middle", text), ("middle", text)))
    mid = only_child(worker, tenant, run["_id"])
    bottom = only_child(worker, tenant, mid["id"])
    assert (mid["status"], bottom["status"]) == ("needs_attention", "needs_attention")
    assert_unknown(worker, tenant, run["_id"], "middle", mid["id"])
    assert_unknown(worker, tenant, mid["id"], "post", bottom["id"])
    assert server.requests == [("POST", "/lost")]


def _three_calls(monkeypatch, calls: list[tuple[str, str]]) -> None:
    """The parent's model: every call in one response; after any result it says it is done."""
    def done(messages: list[ModelMessage]) -> bool:
        return any(isinstance(p, ToolReturnPart) for m in messages for p in m.parts)

    def parts() -> list[ToolCallPart]:
        return [ToolCallPart(tool, {"input": text}, tool_call_id=f"c{i}") for i, (tool, text) in enumerate(calls)]

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("Done.")] if done(messages) else parts())

    async def stream(messages: list[ModelMessage], info: AgentInfo):
        if done(messages):
            yield "Done."
        else:
            yield {i: DeltaToolCall(name=c.tool_name, json_args=json.dumps(c.args), tool_call_id=c.tool_call_id)
                   for i, c in enumerate(parts())}

    monkeypatch.setattr(
        models, "scripted_supervisor_model",
        lambda: FunctionModel(respond, stream_function=stream, model_name="scripted-three"),
    )


def test_the_other_calls_of_the_response_run_once_or_not_at_all(worker, client, tenant, server, monkeypatch):
    """As with a direct tool call: calls run one after another, those before have run once, those after never."""
    echo = publish_agent(worker.engine, tenant, agent_spec("echo", name="Echo"))
    post_id = poster(worker, tenant)
    spec = supervisor_spec({"agent_id": echo, "name": "echo"}, {"agent_id": post_id, "name": "post"})
    _three_calls(monkeypatch, [("echo", "before"), ("post", post()), ("echo", "after")])
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec, input_text="go",
                         app_version=APP_VERSION)
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "needs_attention", run
    kids = children(worker.engine, run_id)
    assert [(k["agent_id"], k["status"]) for k in kids] == [(echo, "completed"), (post_id, "needs_attention")]
    assert server.requests == [("POST", "/lost")]
    calls = [d["tool_call_id"] for _s, _k, t, d in event_rows(worker.engine, run_id) if t == "tool_call"]
    assert calls == ["c0", "c1", "c2"]  # recorded: none is lost
    assert model_requests(worker, run_id) == 1


# ------------------------------------------------------------------------------- stopped from outside


@pytest.mark.parametrize("kind", ["agent", "workflow"])
def test_a_timeout_while_a_write_is_open_ends_the_caller_needs_attention(worker, client, tenant, server, kind):
    spec, text = boss(kind, worker, tenant, "silent", timeout_seconds=4)
    run = run_parent(worker, client, tenant, spec, ask(("post", text), ("post", text)))
    child = only_child(worker, tenant, run["_id"])
    assert child["status"] == "needs_attention", child
    assert_unknown(worker, tenant, run["_id"], "post", child["id"])
    assert server.requests == [("POST", "/silent")]


@pytest.mark.parametrize("kind", ["agent", "workflow"])
def test_a_timeout_two_levels_up(worker, client, tenant, server, kind):
    spec, text = boss(kind, worker, tenant, "silent")
    middle = publish_agent(worker.engine, tenant, {**spec, "name": "Middle"})
    top = supervisor_spec({"agent_id": middle, "name": "middle", "timeout_seconds": 6})
    calls = ask(("post", text))
    run = run_parent(worker, client, tenant, top, ask(("middle", calls), ("middle", calls)))
    mid = only_child(worker, tenant, run["_id"])
    assert mid["status"] == "needs_attention", mid
    assert_unknown(worker, tenant, run["_id"], "middle", mid["id"])
    assert server.requests == [("POST", "/silent")]


def cancel(worker, client, tenant, run_id) -> None:
    """What the API does to cancel a run (eap_api.services.run_cancel)."""
    worker.event_log.append(tenant, run_id, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "alice"})
    client.cancel_workflow(str(run_id), cancel_children=True)
    worker.run_store.cancel_run_tree(tenant, run_id)


@pytest.mark.parametrize("kind", ["agent", "workflow"])
def test_cancelling_the_caller_while_a_write_is_open_ends_it_needs_attention(worker, client, tenant, server, kind):
    spec, text = boss(kind, worker, tenant, "silent")
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec, input_text=ask(("post", text)),
                         app_version=APP_VERSION)
    wait_for(lambda: server.requests, what="the request")
    cancel(worker, client, tenant, run_id)
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "needs_attention", run
    assert only_child(worker, tenant, run_id)["status"] == "needs_attention"


def test_cancelling_the_caller_with_no_open_write_ends_it_failed(worker, client, tenant):
    child = publish_agent(worker.engine, tenant, agent_spec("ticket", tools=("tickets.create",), name="Waits"))
    gated = publish_agent(worker.engine, tenant, {
        **agent_spec("ticket", tools=("tickets.create",), name="Waits"), "approvals": {"tools": ["tickets.create"]},
    }, agent_id=child, version=2)
    spec = supervisor_spec({"agent_id": gated, "name": "waits"})
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec, input_text=ask(("waits", "x")),
                         app_version=APP_VERSION)
    kid = wait_for(lambda: worker.run_store.list_runs(tenant, parent_run_id=run_id), what="the child")[0]
    wait_waiting(worker, uuid.UUID(kid["id"]))
    cancel(worker, client, tenant, run_id)
    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "failed"
    assert only_child(worker, tenant, run_id)["status"] == "failed"


def test_cancelling_only_the_child_workflow_of_a_tool_call(worker, client, tenant, server):
    spec, text = boss("workflow", worker, tenant, "silent")
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec,
                         input_text=ask(("post", text), ("post", text)), app_version=APP_VERSION)
    wait_for(lambda: server.requests, what="the request")
    child = only_child(worker, tenant, run_id)
    cancel(worker, client, tenant, uuid.UUID(child["id"]))
    assert_unknown(worker, tenant, run_id, "post", child["id"])
    assert server.requests == [("POST", "/silent")]


def test_cancelling_only_the_child_workflow_of_a_step_with_on_error_continue(worker, client, tenant, server):
    inner = posting_workflow(worker, tenant, "silent")
    outer = {"name": "Outer", "input_schema": {"type": "object"}, "start": "sub", "steps": [
        {"id": "sub", "type": "workflow", "workflow_id": inner, "input": {}, "on_error": "continue", "next": "after"},
        {"id": "after", "type": "tool", "tool_id": "clock.now", "input": {}},
    ]}
    workflow_id, version_id = publish_workflow(worker.engine, tenant, outer)
    run_id = enqueue_workflow_run(client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id,
                                  version_id=version_id, input_value={}, app_version=APP_VERSION)
    wait_for(lambda: server.requests, what="the request")
    cancel(worker, client, tenant, uuid.UUID(only_child(worker, tenant, run_id)["id"]))
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "needs_attention", run
    keys = [k for _s, k, _t, _d in event_rows(worker.engine, run_id)]
    assert "step:after:started" not in keys


def test_a_child_workflow_that_ends_in_an_error_instead_of_returning(worker, client, tenant, server, monkeypatch):
    """DBOS hands the caller the child's exception, not a result: the child's stored outcome decides."""
    from eap_worker import workflow

    real = workflow.record_spans

    async def fails_for_the_child(run_id, tenant_id):
        if (worker.run_store.get_run(tenant_id, uuid.UUID(run_id)) or {}).get("parent_run_id"):
            raise RuntimeError("boom")
        await real(run_id, tenant_id)

    monkeypatch.setattr(workflow, "record_spans", fails_for_the_child)
    spec, text = boss("agent", worker, tenant)
    run = run_parent(worker, client, tenant, spec, ask(("post", text), ("post", text)))
    assert_unknown(worker, tenant, run["_id"], "post", only_child(worker, tenant, run["_id"])["id"])
    assert server.requests == [("POST", "/lost")]


# ------------------------------------------------------------------------------- background children


def _check_says_unknown(error: dict[str, Any]) -> None:
    said = error["message"]
    assert error["code"] and said.startswith(UNKNOWN_OUTCOME_MESSAGE), said
    assert "hooks.example.com" not in said


@pytest.fixture
def team(worker, client, tenant, api, server):
    """A supervisor whose background helper posts to the server."""
    yield Team(worker, client, tenant, helper={"tools": ["http.request"], "approvals": None})
    with worker.engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "run_subscription_deliveries", "run_subscriptions")
    _cleanup(worker, tenant)


def posts(path: str = "lost") -> str:
    """The task of a `test:orchestrator` helper that sends one POST to `path`."""
    return steps(("http__request", {"method": "POST", "url": f"{HOST}/{path}", "json": {"a": 1}}))


def test_a_background_child_tells_the_parent_conversation_the_outcome_is_unknown(worker, tenant, team):
    chat = Chat(team, posts())
    assert team.finished(chat.child)["status"] == "needs_attention"
    turn = chat.woken(chat.child)
    event = notice_of(turn)
    assert event["status"] == "failed" and event["source"]["run_status"] == "needs_attention"
    _check_says_unknown(event["error"])


def test_a_background_child_stopped_with_an_open_write_says_the_same(worker, client, tenant, team, server):
    chat = Chat(team, posts("silent"))
    wait_for(lambda: server.requests, what="the request")
    cancel(worker, client, tenant, uuid.UUID(chat.child))
    event = notice_of(chat.woken(chat.child))
    assert event["status"] == "cancelled" and event["source"]["run_status"] == "needs_attention"
    _check_says_unknown(event["error"])


def test_the_notice_to_a_running_parent_without_a_conversation_says_the_same(worker, tenant, team):
    held = Waiting(team, posts())
    assert team.finished(held.child)["status"] == "needs_attention"
    tick()
    tick()
    team.approve(held.parent)
    assert team.finished(held.parent)["status"] == "completed"
    (received,) = team.events(held.parent, "agent_message_received")
    notice = json.loads(received["body"])
    assert notice["status"] == "needs_attention"
    _check_says_unknown(notice["error"])
