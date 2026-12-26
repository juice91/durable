"""Publishing what names a service connection: what an `http.request` step must say (problems), and the warnings for a
connection that does not exist or that a step cannot use."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import text

from eap_run_store.agent_checks import agent_connection_warnings
from eap_run_store.kb_sources import ConnectionStore
from eap_run_store.workflow_checks import connection_warnings, reference_problems
from eap_schemas import AgentSpec
from eap_schemas.workflows import WorkflowSpec


def workflow(*inputs: dict[str, Any], tool_id: str = "http.request") -> WorkflowSpec:
    ids = [f"call_{i}" for i in range(len(inputs))]
    return WorkflowSpec.model_validate({
        "name": "t", "input_schema": {"type": "object"}, "start": ids[0],
        "steps": [
            {"id": ids[i], "type": "tool", "tool_id": tool_id, "input": {"method": "GET", **inputs[i]},
             **({"next": ids[i + 1]} if i + 1 < len(inputs) else {})}
            for i in range(len(inputs))
        ],
    })


def problems(spec: WorkflowSpec) -> list[str]:
    return reference_problems(None, spec, "t1")  # no agent, workflow or judge step: no query


@pytest.mark.parametrize("input_", [
    {"url": "https://a.example.com/"},
    {"url": {"$ref": "input.next"}},
    {"connection": "crm", "path": "/a"},
    {"connection": "crm", "path": {"$template": "/a/{{input.id}}"}},
    {"connection": "crm", "url": "https://a.example.com/x"},
    {"connection": "crm", "url": {"$ref": "input.next"}},
])
def test_a_step_that_says_what_to_call_has_no_problem(input_):
    assert problems(workflow(input_)) == []


@pytest.mark.parametrize(("input_", "says"), [
    ({}, "or a `connection`"),
    ({"path": "/a"}, "needs a connection"),
    ({"url": "https://a.example.com/", "path": "/a"}, "needs a connection"),
    ({"connection": "crm"}, "exactly one of path and url"),
    ({"connection": "crm", "path": "/a", "url": "https://a.example.com/"}, "exactly one of path and url"),
    ({"connection": {"$ref": "input.name"}, "path": "/a"}, "literal"),
    ({"connection": {"$template": "{{input.name}}"}, "path": "/a"}, "literal"),
])
def test_a_step_that_does_not_is_a_problem(input_, says):
    (problem,) = problems(workflow(input_))
    assert problem.startswith("step 'call_0'") and says in problem


def test_the_unsafe_tool_takes_no_connection(monkeypatch):
    monkeypatch.setenv("EAP_HTTP_UNSAFE_ALLOW_HOSTS", "erp.test.svc")
    found = problems(workflow({"connection": "crm", "url": "http://erp.test.svc/x"}, tool_id="http.request_unsafe"))
    assert len(found) == 1 and "connection" in found[0]


@pytest.fixture
def connections(engine, test_tenant):
    store = ConnectionStore(engine)
    for name, kind in (("crm", "api_token"), ("source", "oauth2_client_credentials")):
        store.create(test_tenant, name=name, kind=kind, base_url="https://api.example.com", config={},
                     credential_refs={}, service="custom")
    yield
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM settings_connections WHERE tenant_id = :t"), {"t": test_tenant})


def test_a_workflow_is_warned_about_a_connection_it_cannot_use(engine, test_tenant, connections):
    spec = workflow(
        {"connection": "crm", "path": "/a"}, {"connection": "nope", "path": "/a"},
        {"connection": "source", "path": "/a"}, {"url": "https://a.example.com/"},
    )
    with engine.connect() as conn:
        found = connection_warnings(conn, spec, test_tenant)
    assert [(w["code"], w["path"]) for w in found] == [
        ("connection_not_found", "steps[1]"), ("connection_mode_unsupported", "steps[2]")]
    assert "nope" in found[0]["message"] and "step 'call_2'" in found[1]["message"]


def test_an_agent_is_warned_the_same_way(engine, test_tenant, connections):
    spec = AgentSpec.model_validate({
        "name": "a", "instructions": "x", "model": {"provider": "test", "name": "echo"},
        "connections": ["crm", "nope", "source"],
    })
    with engine.connect() as conn:
        found = agent_connection_warnings(conn, test_tenant, spec)
    assert [(w["code"], w["path"]) for w in found] == [
        ("connection_not_found", "connections[1]"), ("connection_mode_unsupported", "connections[2]")]
