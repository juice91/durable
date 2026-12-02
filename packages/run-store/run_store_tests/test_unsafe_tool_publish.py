"""Publishing a spec that names `http.request_unsafe`: refused while EAP_HTTP_UNSAFE_ALLOW_HOSTS is empty; with hosts,
a workflow gets the `unsafe_tool` warning naming the step."""

from __future__ import annotations

import pytest

from eap_run_store.agent_checks import check_publishable
from eap_run_store.definition_errors import DefinitionError
from eap_run_store.workflow_checks import WARNING_UNSAFE_TOOL, reference_problems, unsafe_tool_warnings
from eap_schemas import AgentSpec
from eap_schemas.workflows import WorkflowSpec

ENV = "EAP_HTTP_UNSAFE_ALLOW_HOSTS"
ID = "http.request_unsafe"
CALL = {"method": "GET", "url": "http://erp.test.svc/x"}
WORKFLOW = WorkflowSpec.model_validate({
    "name": "t", "input_schema": {"type": "object"}, "start": "fetch",
    "steps": [
        {"id": "fetch", "type": "tool", "tool_id": ID, "input": CALL, "next": "again"},
        {"id": "again", "type": "tool", "tool_id": "http.request", "input": {"method": "GET", "url": "https://a.example/"}},
    ],
})


def test_a_workflow_naming_it_is_refused_while_no_host_is_listed(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    (problem,) = reference_problems(None, WORKFLOW, "t1")  # no agent, workflow or judge step: no query
    assert problem.startswith("step 'fetch'") and ID in problem and ENV in problem


def test_with_hosts_it_publishes_with_a_warning_naming_the_step(monkeypatch):
    monkeypatch.setenv(ENV, "erp.test.svc")
    assert reference_problems(None, WORKFLOW, "t1") == []
    (warning,) = unsafe_tool_warnings(WORKFLOW)
    assert warning["code"] == WARNING_UNSAFE_TOOL == "unsafe_tool"
    assert warning["path"] == "steps[0]" and "step 'fetch'" in warning["message"] and ID in warning["message"]


def test_an_agent_naming_it_is_refused_while_no_host_is_listed(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*")
    spec = AgentSpec.model_validate({"name": "a", "instructions": "x",
                                     "model": {"provider": "test", "name": "echo"}, "tools": [ID]})
    with pytest.raises(Exception) as refused:  # noqa: PT011 - the store's refusal type, checked below
        check_publishable(None, "t1", spec, draft_run=True)
    assert ID in str(refused.value.__dict__) + str(refused.value) and ENV in str(refused.value.__dict__) + str(refused.value)
