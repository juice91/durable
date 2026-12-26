"""`http.request` through a connection, in runs (real worker, Postgres and stores; a mock transport answers).

A call through a connection raises no approval card unless the agent lists the tool in `approvals.tools`; the run's
records hold the connection's name and never a value; the secret's name is recorded on the run tree. All values are
obviously fake."""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any

import httpx2
import pytest
from eap_iam.testing import FakeGrantEngine
from eap_run_store.kb_sources import ConnectionStore
from eap_run_store.run_secrets import secret_names
from eap_run_store.secrets import SecretStore
from eap_secrets import load_keyring
from sqlalchemy import text

from eap_worker import grants, http_tool
from worker_tests.conftest import APP_VERSION, event_rows, ticket_spec, wait_terminal
from worker_tests.test_agent_grants import _denials, _grant
from worker_tests.test_secrets_request import everything_recorded
from worker_tests.test_tool_approval import decide, events, start, wait_waiting
from worker_tests.workflow_run_helpers import (
    cleanup_definitions,
    enqueue_workflow_run,
    publish_agent,
    publish_workflow,
    wait_event,
)

FAKE = "fake-not-a-real-crm-token-7731"
BASE = "https://api.example.com"
SENT: list[httpx2.Request] = []


@pytest.fixture(autouse=True)
def _keyring(mcp_env):
    return mcp_env


@pytest.fixture(autouse=True)
def mock_wire(monkeypatch, worker):
    SENT.clear()

    def handler(request: httpx2.Request) -> httpx2.Response:
        SENT.append(request)
        # `/echo` repeats the token to a request that did not carry it.
        return httpx2.Response(200, json={"auth": request.headers.get("authorization"),
                                          "echo": FAKE if request.url.path == "/echo" else None})

    monkeypatch.setattr(
        http_tool, "new_client",
        lambda policy, timeout_s: httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )


@pytest.fixture
def secrets_store(worker):
    return SecretStore(worker.engine, load_keyring())


@pytest.fixture
def crm(worker, tenant, secrets_store):
    """Connection `crm` with its stored token (pasted with a newline)."""
    secrets_store.put(tenant, "crm_token", FAKE + "\n", "test")
    connection = ConnectionStore(worker.engine).create(
        tenant, name="crm", kind="api_token", base_url=BASE, config={},
        credential_refs={"token": "secret:crm_token"}, service="custom",
    )
    yield connection
    with worker.engine.begin() as conn:
        for table in ("settings_connections", "tenant_secrets"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant})
    cleanup_definitions(worker.engine, tenant)


def spec(**changes: Any) -> dict[str, Any]:
    return {**ticket_spec(tools=("http.request",), model="approval"), "connections": ["crm"], **changes}


def prompt(**args: Any) -> str:
    return json.dumps({"tool": "http__request", "args": {
        "method": "POST", "connection": "crm", "path": "/crm/v3/objects", **args}})


def outputs(worker, run_id) -> list[dict[str, Any]]:
    return [d for _s, _k, t, d in event_rows(worker.engine, run_id) if t == "tool_result"]


def workflow(*steps: dict[str, Any]) -> dict[str, Any]:
    chained = [{**step, "next": steps[i + 1]["id"]} if i + 1 < len(steps) else step for i, step in enumerate(steps)]
    return {"name": "Sync", "input_schema": {"type": "object"}, "start": steps[0]["id"], "steps": chained}


def step(step_id: str, **input_: Any) -> dict[str, Any]:
    return {"id": step_id, "type": "tool", "tool_id": "http.request", "input": input_}


def run_workflow(worker, client, tenant, definition: tuple[str, str]) -> tuple[Any, dict[str, Any]]:
    workflow_id, version_id = definition
    run_id = enqueue_workflow_run(client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id,
                                  version_id=version_id, input_value={}, app_version=APP_VERSION)
    return run_id, wait_terminal(worker.run_store, tenant, run_id)


def test_an_agent_calls_through_its_connection_without_a_card(worker, client, tenant, crm):
    run_id = start(worker, client, tenant, spec(), prompt())
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert not [e for e in event_rows(worker.engine, run_id) if e[2] == "tool_approval_waiting"]
    (request,) = SENT
    assert str(request.url) == f"{BASE}/crm/v3/objects" and request.headers["authorization"] == f"Bearer {FAKE}"
    (result,) = outputs(worker, run_id)
    assert result["content"]["json"]["auth"] == "Bearer [REDACTED]"
    recorded = everything_recorded(worker, tenant, run_id)
    assert FAKE not in recorded and "crm" in recorded
    assert secret_names(worker.engine, tenant, run_id) == ["crm_token"]
    assert ConnectionStore(worker.engine).get(tenant, crm.id).last_used_at is not None


def test_listing_the_tool_in_approvals_makes_the_call_wait(worker, client, tenant, crm):
    run_id = start(worker, client, tenant, spec(approvals={"tools": ["http.request"]}), prompt())
    (waiting,) = wait_waiting(worker, run_id)
    assert waiting["summary"] == "POST /crm/v3/objects through connection crm"
    assert SENT == []
    decide(worker, client, tenant, run_id, waiting["tool_call_id"])
    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed"
    assert len(SENT) == 1
    assert events(worker, run_id)[f"tool:{waiting['tool_call_id']}:result"][1]["status"] == "ok"


def test_a_connection_the_agent_does_not_list_is_refused(worker, client, tenant, crm):
    run_id = start(worker, client, tenant, spec(connections=[]), prompt())
    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed"
    (result,) = outputs(worker, run_id)
    assert result["content"]["error"]["code"] == "connection_not_granted" and SENT == []


def test_a_workflow_step_sends_once_and_later_results_of_the_run_are_masked(worker, client, tenant, crm):
    definition = publish_workflow(worker.engine, tenant, workflow(
        step("call", method="POST", connection="crm", path="/crm/v3/objects"),
        step("other", method="GET", url="https://hooks.example.com/echo"),
    ))
    run_id, run = run_workflow(worker, client, tenant, definition)
    assert run["status"] == "completed", run["error"]
    kinds = {e[2] for e in event_rows(worker.engine, run_id)}
    assert not kinds & {"tool_approval_waiting", "step_waiting"}
    first, second = SENT
    assert first.headers["authorization"] == f"Bearer {FAKE}" and "authorization" not in second.headers
    started = wait_event(worker.engine, run_id, "step:call:started")["data"]["input"]
    assert (started["connection"], started["path"]) == ("crm", "/crm/v3/objects") and "url" not in started
    completed = wait_event(worker.engine, run_id, "step:other:completed")["data"]["output"]
    assert completed["json"]["echo"] == "[REDACTED]"
    assert FAKE not in everything_recorded(worker, tenant, run_id)


def test_basic_encoded_pair_is_masked_in_later_results(worker, client, tenant, crm, secrets_store, monkeypatch):
    ConnectionStore(worker.engine).create(
        tenant, name="legacy", kind="basic", base_url=BASE, config={"auth": {"username": "svc"}},
        credential_refs={"password": "secret:crm_token"}, service="custom",
    )
    pair = base64.b64encode(f"svc:{FAKE}".encode()).decode()

    def handler(request: httpx2.Request) -> httpx2.Response:
        SENT.append(request)
        return httpx2.Response(200, json={"seen": pair})

    monkeypatch.setattr(
        http_tool, "new_client",
        lambda policy, timeout_s: httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    definition = publish_workflow(worker.engine, tenant, workflow(
        step("call", method="GET", connection="legacy", path="/a"),
        step("other", method="GET", url="https://hooks.example.com/x"),
    ))
    run_id, run = run_workflow(worker, client, tenant, definition)
    assert run["status"] == "completed", run["error"]
    assert SENT[0].headers["authorization"] == f"Basic {pair}"
    for step_id in ("call", "other"):
        output = wait_event(worker.engine, run_id, f"step:{step_id}:completed")["data"]["output"]
        assert output["json"]["seen"] == "[REDACTED]"
    assert pair not in everything_recorded(worker, tenant, run_id)


@pytest.mark.parametrize(("change", "message"), [
    ("disable", "the connection is disabled"), ("delete", "a secret of the connection is missing")])
def test_a_change_after_publishing_fails_the_step_and_sends_nothing(
    worker, client, tenant, crm, change, message,
):
    definition = publish_workflow(worker.engine, tenant, workflow(
        step("call", method="POST", connection="crm", path="/a")))
    if change == "disable":
        ConnectionStore(worker.engine).update(tenant, crm.id, enabled=False)
    else:
        with worker.engine.begin() as conn:
            conn.execute(text("DELETE FROM tenant_secrets WHERE tenant_id = :t"), {"t": tenant})
    _run_id, run = run_workflow(worker, client, tenant, definition)
    assert run["status"] == "failed" and message in run["error"] and SENT == []


def test_under_enforcement_the_grant_is_on_the_connection(worker, client, tenant, crm, monkeypatch):
    engine = FakeGrantEngine()
    grants.set_policy_engine(engine)
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    try:
        definition = spec()
        agent_id = publish_agent(worker.engine, tenant, definition)

        def run() -> Any:
            run_id = start(worker, client, tenant, definition, prompt(), agent_id=uuid.UUID(agent_id))
            assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed"
            return run_id

        refused = run()
        ((_key, data),) = _denials(worker, refused)
        assert data["message"] == f"agent {definition['name']} is not authorized to use connection crm"
        (result,) = outputs(worker, refused)
        assert result["content"]["error"]["code"] == "connection_not_granted" and SENT == []

        _grant(engine, "agent", agent_id, "connection", crm.id)  # no grant on the secret: not needed
        granted = run()
        assert not _denials(worker, granted) and len(SENT) == 1
    finally:
        grants.set_policy_engine(None)
