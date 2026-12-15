"""A lost answer in runs (real worker, Postgres, a real local server that reads the request and closes): the run
ends `needs_attention` with `side_effect_outcome_unknown`, whoever the caller is, and the request arrives once.

`http.request` is https only, so its client here sends what it is given for `hooks.example.com` to the local
server in plain HTTP; the sockets, and httpx2's report of what was sent, are real."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel

from eap_secrets import load_keyring
from eap_worker import http_tool, models
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, ticket_spec, wait_terminal
from worker_tests.lost_answer_server import CLOSE, LostServer
from worker_tests.test_secrets_request import everything_recorded
from worker_tests.tool_run_helpers import enqueue_tool_run
from worker_tests.workflow_run_helpers import cleanup_definitions, enqueue_workflow_run, publish_workflow

FAKE = "FAKE-lost-run-credential-5b1d"
URL = "https://hooks.example.com/private-path"
CALL = {"method": "POST", "url": URL, "json": {"a": 1}}


@pytest.fixture(autouse=True)
def _env(mcp_env, monkeypatch, worker):
    monkeypatch.setenv("EAP_HTTP_UNSAFE_ALLOW_HOSTS", "127.0.0.1")
    worker.__dict__.pop("allowed_tools", None)  # cached from the environment of an earlier test
    yield
    worker.__dict__.pop("allowed_tools", None)


@pytest.fixture
def server(monkeypatch, worker):
    """The server behind `hooks.example.com`."""
    with LostServer(CLOSE) as server:
        class ToServer(httpx2.AsyncHTTPTransport):
            async def handle_async_request(self, request):
                request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=server.port)
                return await super().handle_async_request(request)

        monkeypatch.setattr(http_tool, "new_client",
                            lambda policy, timeout_s: httpx2.AsyncClient(transport=ToServer(), timeout=timeout_s))
        yield server


def assert_needs_attention(worker, tenant, run_id) -> dict[str, Any]:
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "needs_attention", run
    assert run["error"].startswith("SideEffectOutcomeUnknown"), run["error"]
    ends = [e for e in event_rows(worker.engine, run_id) if e[2] == "run_failed"]
    assert ends, event_rows(worker.engine, run_id)
    assert "side_effect_outcome_unknown" in everything_recorded(worker, tenant, run_id)
    assert "private-path" not in run["error"] and "hooks.example.com" not in run["error"]
    return run


# ------------------------------------------------------------------------------- an agent run


def _retrying_model() -> FunctionModel:
    """Calls the POST again as long as it has no answer from the service, at most three times."""

    def done(messages: list[ModelMessage]) -> bool:
        returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        return len(returns) >= 3 or bool(returns and "status" in returns[-1].content)

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("Done.") if done(messages) else ToolCallPart("http__request", CALL)])

    async def stream(messages: list[ModelMessage], info: AgentInfo):
        yield "Done." if done(messages) else {0: DeltaToolCall(name="http__request", json_args=json.dumps(CALL))}

    return FunctionModel(respond, stream_function=stream, model_name="scripted-retrying")


def test_an_agent_run_ends_needs_attention_and_the_model_cannot_call_again(worker, client, tenant, server, monkeypatch):
    monkeypatch.setattr(models, "scripted_approval_model", _retrying_model)
    run_id = enqueue_run(
        client, worker.run_store, tenant_id=tenant, app_version=APP_VERSION,
        spec=ticket_spec(tools=("http.request",), model="approval"), input_text="post it",
    )
    assert_needs_attention(worker, tenant, run_id)
    assert server.requests == [("POST", "/private-path")]
    results = [e for e in event_rows(worker.engine, run_id) if e[2] == "tool_result"]
    assert "http_connect_failed" not in json.dumps([list(map(str, e)) for e in results])


# ------------------------------------------------------------------------------- workflow steps


def _step(sid: str = "post", tool_id: str = "http.request", **more: Any) -> dict[str, Any]:
    return {"id": sid, "type": "tool", "tool_id": tool_id, "input": CALL, **more}


def _workflow(start: dict[str, Any]) -> dict[str, Any]:
    return {"name": "Lost", "input_schema": {"type": "object"}, "start": start["id"], "steps": [start]}


def _run_workflow(worker, client, tenant, spec, input_value=None):
    workflow_id, version_id = publish_workflow(worker.engine, tenant, spec)
    return enqueue_workflow_run(client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id,
                                version_id=version_id, input_value=input_value or {}, app_version=APP_VERSION)


LOOP = {"id": "again", "type": "loop", "max_iterations": 3,
        "until": {"op": "eq", "left": {"$ref": "loop.again.index"}, "right": 2},
        "body": {"start": "post", "steps": [_step(on_error="continue")]}}
FOREACH = {"id": "each", "type": "foreach", "items": {"$ref": "input.items"}, "max_items": 5,
           "on_item_error": "collect", "body": {"start": "post", "steps": [_step()]}}


@pytest.mark.parametrize("start", [_step(), _step(on_error="continue"), LOOP, FOREACH],
                         ids=["default", "continue", "loop", "foreach-collect"])
def test_a_workflow_step_ends_needs_attention_after_one_request(worker, client, tenant, server, start):
    try:
        run_id = _run_workflow(worker, client, tenant, _workflow(start), {"items": ["a", "b", "c"]})
        assert_needs_attention(worker, tenant, run_id)
        assert server.requests == [("POST", "/private-path")]
    finally:
        cleanup_definitions(worker.engine, tenant)


def test_replaying_the_step_does_not_send_again(worker, client, tenant, server):
    try:
        run_id = _run_workflow(worker, client, tenant, _workflow(_step()))
        assert_needs_attention(worker, tenant, run_id)
        (call,) = [s for s in client.list_workflow_steps(str(run_id))
                   if s["function_name"] == "eap.workflow_tool_call"]
        # a fork from the tool step runs it again, against the same side-effect key
        fork = client.fork_workflow(str(run_id), call["function_id"], application_version=APP_VERSION)
        fork.get_result()
        replayed = [s for s in client.list_workflow_steps(fork.workflow_id)
                    if s["function_name"] == "eap.workflow_tool_call"]
        assert "SideEffectOutcomeUnknown" in type(replayed[0]["error"]).__name__
        assert server.requests == [("POST", "/private-path")]
    finally:
        cleanup_definitions(worker.engine, tenant)


def test_the_unsafe_tool_with_a_secret_records_neither_url_nor_value(worker, client, tenant):
    """The real guarded transport, to a listed host."""
    from eap_run_store.secrets import SecretStore

    SecretStore(worker.engine, load_keyring()).put(tenant, "pwd-lost", FAKE, "alice")
    with LostServer(CLOSE) as server:
        _unsafe_put(worker, client, tenant, server)


def _unsafe_put(worker, client, tenant, server):
    step = {"id": "post", "type": "tool", "tool_id": "http.request_unsafe", "input": {
        "method": "PUT", "url": server.url("private-path"), "headers": {"Authorization": "Bearer secret:pwd-lost"}}}
    try:
        run_id = _run_workflow(worker, client, tenant, _workflow(step))
        run = assert_needs_attention(worker, tenant, run_id)
        assert server.requests == [("PUT", "/private-path")]
        assert FAKE not in everything_recorded(worker, tenant, run_id) and FAKE not in run["error"]
        failures = [str(e) for e in event_rows(worker.engine, run_id) if e[2] in ("step_failed", "run_failed")]
        assert failures and not any("private-path" in f or "127.0.0.1" in f for f in failures)
    finally:
        cleanup_definitions(worker.engine, tenant)


# ------------------------------------------------------------------------------- a tool run


def test_a_tool_run_ends_needs_attention(worker, client, tenant, server):
    run_id = enqueue_tool_run(client, worker.run_store, tenant_id=tenant, tool_id="http.request", args=CALL,
                              app_version=APP_VERSION)
    assert_needs_attention(worker, tenant, run_id)
    assert server.requests == [("POST", "/private-path")]
