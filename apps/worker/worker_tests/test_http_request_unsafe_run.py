"""`http.request_unsafe` in runs (real worker, mock transport): an agent's call always waits for a person, secret or
not; a workflow tool step runs as published; without the setting a run may not call it."""

from __future__ import annotations

import json

import httpx2
import pytest

from eap_secrets.outbound import OutboundPolicy
from eap_worker import http_tool
from worker_tests.conftest import APP_VERSION, event_rows, ticket_spec, wait_terminal
from worker_tests.test_tool_approval import decide, start, wait_waiting
from worker_tests.workflow_run_helpers import cleanup_definitions, enqueue_workflow_run, publish_workflow

ENV = "EAP_HTTP_UNSAFE_ALLOW_HOSTS"
ID = "http.request_unsafe"
URL = "http://erp.test.svc:8069/x"
SENT: list[httpx2.Request] = []


@pytest.fixture(autouse=True)
def _env(mcp_env, monkeypatch, worker):
    monkeypatch.setenv(ENV, "erp.test.svc")
    worker.__dict__.pop("allowed_tools", None)  # cached from the environment of an earlier test
    yield
    worker.__dict__.pop("allowed_tools", None)


@pytest.fixture(autouse=True)
def mock_wire(monkeypatch, worker):
    SENT.clear()

    def handler(request: httpx2.Request) -> httpx2.Response:
        SENT.append(request)
        return httpx2.Response(200, json={"ok": True})

    monkeypatch.setattr(
        http_tool, "new_client",
        lambda policy, timeout_s: httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )


def prompt() -> str:
    return json.dumps({"tool": "http__request_unsafe", "args": {"method": "GET", "url": URL}})


def test_an_agent_call_without_any_secret_waits_for_a_person(worker, client, tenant):
    spec = ticket_spec(tools=(ID,), model="approval")  # no `approvals` at all
    run_id = start(worker, client, tenant, spec, prompt())
    (waiting,) = wait_waiting(worker, run_id)
    assert waiting["tool_name"] == "http__request_unsafe" and waiting["summary"] == "GET erp.test.svc:8069/x"
    assert SENT == []
    decide(worker, client, tenant, run_id, waiting["tool_call_id"])
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    (request,) = SENT
    assert str(request.url) == URL


def test_a_denied_call_sends_nothing(worker, client, tenant):
    run_id = start(worker, client, tenant, ticket_spec(tools=(ID,), model="approval"), prompt())
    (waiting,) = wait_waiting(worker, run_id)
    decide(worker, client, tenant, run_id, waiting["tool_call_id"], approve=False)
    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed"
    assert SENT == []


def _workflow() -> dict:
    return {"name": "Erp", "input_schema": {"type": "object"}, "start": "call",
            "steps": [{"id": "call", "type": "tool", "tool_id": ID, "input": {"method": "GET", "url": URL}}]}


def _run(worker, client, tenant) -> tuple[dict, list]:
    workflow_id, version_id = publish_workflow(worker.engine, tenant, _workflow())
    try:
        run_id = enqueue_workflow_run(client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id,
                                      version_id=version_id, input_value={}, app_version=APP_VERSION)
        return wait_terminal(worker.run_store, tenant, run_id), event_rows(worker.engine, run_id)
    finally:
        cleanup_definitions(worker.engine, tenant)


def test_a_workflow_tool_step_runs_without_approval(worker, client, tenant):
    run, events = _run(worker, client, tenant)
    assert run["status"] == "completed", run["error"]
    assert not {e[2] for e in events} & {"tool_approval_waiting", "step_waiting"} and len(SENT) == 1


def test_a_published_step_may_not_run_once_the_list_is_emptied(worker, client, tenant, monkeypatch):
    monkeypatch.delenv(ENV)
    worker.__dict__.pop("allowed_tools", None)
    run, _events = _run(worker, client, tenant)
    assert run["status"] == "failed" and "ToolNotAllowedError" in run["error"] and SENT == []
