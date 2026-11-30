"""One rule for secret references in every tool call of a run (real worker; all values are fake).

- A workflow step resolves a reference only where its published definition writes it; the same text arriving
  as run data stays text.
- A built-in tool receives the same value from an agent run and from a workflow step.
- A reference the model chose waits for an approval, whatever the tool."""

from __future__ import annotations

import json

import httpx2
import psycopg
import pytest
from sqlalchemy import text

from eap_secrets import load_keyring
from eap_worker import http_tool
from worker_tests.conftest import APP_VERSION, DBOS_DB_URL, event_rows, ticket_spec, wait_terminal
from worker_tests.test_secrets_request import FAKE, everything_recorded
from worker_tests.test_tool_approval import decide, start, wait_waiting
from worker_tests.workflow_run_helpers import cleanup_definitions, enqueue_workflow_run, publish_workflow

URL = "https://hooks.example.com/x"
REF = "secret:hook-token"
SENT: list[httpx2.Request] = []


@pytest.fixture(autouse=True)
def _env(mcp_env, monkeypatch, worker, tenant):
    SENT.clear()

    def handler(request: httpx2.Request) -> httpx2.Response:
        SENT.append(request)
        return httpx2.Response(200, json={})

    monkeypatch.setattr(
        http_tool, "new_client", lambda policy, t: httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    )
    from eap_run_store.secrets import SecretStore

    SecretStore(worker.engine, load_keyring()).put(tenant, "hook-token", FAKE, "alice")
    yield
    with worker.engine.begin() as conn:
        conn.execute(text("DELETE FROM tenant_secrets WHERE tenant_id = :t"), {"t": tenant})
    cleanup_definitions(worker.engine, tenant)


def run_step(worker, client, tenant, tool_id, step_input, input_value=None):
    workflow = {
        "name": "Call", "input_schema": {"type": "object"}, "start": "call",
        "steps": [{"id": "call", "type": "tool", "tool_id": tool_id, "input": step_input}],
    }
    workflow_id, version_id = publish_workflow(worker.engine, tenant, workflow)
    run_id = enqueue_workflow_run(client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id,
                                  version_id=version_id, input_value=input_value or {}, app_version=APP_VERSION)
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    return run_id


def test_a_reference_arriving_as_run_data_stays_text(worker, client, tenant):
    run_id = run_step(
        worker, client, tenant, "http.request",
        {"method": "POST", "url": URL,
         "headers": {"X-Ref": {"$ref": "input.value"}, "X-Text": {"$template": "see {{input.value}}"}},
         "json": {"a": {"$ref": "input.value"}, "b": {"$template": "{{input.value}}"}, "c": {"$ref": "input.nested"}}},
        {"value": REF, "nested": {"deep": [REF]}},
    )
    (request,) = SENT
    assert request.headers["x-ref"] == REF and request.headers["x-text"] == f"see {REF}"
    assert json.loads(request.content) == {"a": REF, "b": REF, "c": {"deep": [REF]}}
    assert FAKE not in everything_recorded(worker, tenant, run_id)


def test_a_reference_the_definition_writes_is_resolved_beside_run_data(worker, client, tenant):
    run_id = run_step(
        worker, client, tenant, "http.request",
        {"method": "POST", "url": URL,
         "headers": {"Authorization": {"$template": "Bearer secret:hook-token {{input.suffix}}"}},
         "json": {"password": REF}},
        {"suffix": "secret:other"},
    )
    (request,) = SENT
    assert request.headers["authorization"] == f"Bearer {FAKE} secret:other"
    assert json.loads(request.content) == {"password": FAKE}
    assert FAKE not in everything_recorded(worker, tenant, run_id)


def _ticket_titles(worker, tenant) -> list[str]:
    with worker.engine.connect() as conn:
        return [r[0] for r in conn.execute(
            text("SELECT title FROM fake_external_tickets WHERE tenant_id = :t"), {"t": tenant})]


def test_a_workflow_step_resolves_a_built_in_tools_reference_like_an_agent_run(worker, client, tenant):
    run_id = run_step(worker, client, tenant, "tickets.create", {"title": REF, "body": "b"})
    assert _ticket_titles(worker, tenant) == [FAKE]
    assert FAKE not in everything_recorded(worker, tenant, run_id)


def test_a_reference_the_model_chose_waits_for_approval(worker, client, tenant):
    spec = ticket_spec(tools=("tickets.create",), model="approval")  # no `approvals` at all
    run_id = start(worker, client, tenant, spec,
                   json.dumps({"tool": "tickets.create", "args": {"title": REF, "body": "b"}}))
    (waiting,) = wait_waiting(worker, run_id, timeout=30)
    assert _ticket_titles(worker, tenant) == [] and FAKE not in json.dumps(waiting)
    decide(worker, client, tenant, run_id, waiting["tool_call_id"])
    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed"
    assert _ticket_titles(worker, tenant) == [FAKE]
    assert FAKE not in everything_recorded(worker, tenant, run_id)
    assert [t for _s, _k, t, _d in event_rows(worker.engine, run_id) if t == "tool_approval_waiting"] != []


def test_a_run_with_tools_records_the_rule_it_follows_and_one_without_records_nothing(worker, client, tenant):
    def markers(spec) -> list[str]:
        run_id = start(worker, client, tenant, spec, "hello")
        assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed"
        schema = worker.settings.dbos_system_schema
        with psycopg.connect(DBOS_DB_URL, connect_timeout=5) as conn:
            return [r[0] for r in conn.execute(
                f'SELECT function_name FROM "{schema}".operation_outputs WHERE workflow_uuid = %s', (str(run_id),)
            ) if r[0].startswith("DBOS.patch-")]

    assert markers(ticket_spec()) == ["DBOS.patch-guarded-tool-calls"]
    assert markers(ticket_spec(tools=(), model="echo")) == []
