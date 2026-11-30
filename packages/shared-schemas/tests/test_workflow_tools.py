"""`spec.workflow_tools`: the ref, its dump shape and hash stability, names, permissions and the Architect format."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from eap_schemas import AgentSpec, canonical_spec_hash
from eap_schemas.architect import Allowlist, AllowlistModel, AllowlistWorkflow, ArchitectAgentSpec, compile_agent
from eap_schemas.architect_seed import drafter_output_schema, filter_draft
from eap_schemas.permissions import implied_permissions
from eap_schemas.workflow_tools import (
    WorkflowToolRef,
    tool_parameters_schema,
    workflow_tool_child_run_id,
    workflow_tool_default_name,
)

W1 = str(uuid.uuid4())
W2 = str(uuid.uuid4())


def _spec(**extra):
    return {"name": "A", "instructions": "i", "model": {"provider": "test", "name": "echo"}, **extra}


def test_a_spec_without_workflow_tools_keeps_its_dump_and_hash():
    plain = AgentSpec.model_validate(_spec())
    empty = AgentSpec.model_validate(_spec(workflow_tools=[]))
    assert "workflow_tools" not in empty.model_dump(mode="json")
    assert canonical_spec_hash(plain) == canonical_spec_hash(empty)


def test_defaults_are_left_out_and_set_fields_kept():
    spec = AgentSpec.model_validate(_spec(workflow_tools=[
        {"workflow_id": W1.upper(), "version": "latest", "mode": "wait", "timeout_seconds": 300, "max_calls_per_run": 5},
        {"workflow_id": W2, "name": "refund", "version": 2, "mode": "background", "timeout_seconds": 86400,
         "description": " Refunds. "},
    ]))
    assert spec.model_dump(mode="json")["workflow_tools"] == [
        {"workflow_id": W1},
        {"workflow_id": W2, "name": "refund", "version": 2, "mode": "background", "timeout_seconds": 86400,
         "description": "Refunds."},
    ]


@pytest.mark.parametrize("bad", [
    {"workflow_id": "x"}, {"timeout_seconds": 0}, {"timeout_seconds": 86401}, {"max_calls_per_run": 21},
    {"version": 0}, {"version": "oldest"}, {"version": True}, {"mode": "async"}, {"name": "Bad Name"}, {"extra": 1},
])
def test_bad_refs_are_refused(bad):
    with pytest.raises(ValidationError):
        WorkflowToolRef.model_validate({"workflow_id": W1, **bad})


@pytest.mark.parametrize("refs,extra", [
    ([{"workflow_id": W1}, {"workflow_id": W1}], {}),
    ([{"workflow_id": W1, "name": "x"}, {"workflow_id": W2, "name": "x"}], {}),
    ([{"workflow_id": str(uuid.uuid4())} for _ in range(9)], {}),
    ([{"workflow_id": W1, "name": "http__request"}], {"tools": ["http.request"]}),
    ([{"workflow_id": W1, "name": "helper"}], {"agent_tools": [{"agent_id": W2, "name": "helper"}]}),
    ([{"workflow_id": W1, "name": "retrieve"}], {}),
])
def test_duplicates_the_limit_and_name_conflicts(refs, extra):
    with pytest.raises(ValidationError):
        AgentSpec.model_validate(_spec(workflow_tools=refs, **extra))


def test_default_name_parameters_and_child_id():
    assert workflow_tool_default_name("Refund Request!", W1) == "refund_request"
    assert workflow_tool_default_name("2024 report", W1) == "workflow_2024_report"
    assert workflow_tool_default_name(None, W1) == f"workflow_{W1.replace('-', '')[:8]}"
    assert tool_parameters_schema({}) == {"type": "object"}
    assert tool_parameters_schema({"properties": {"a": {}}})["type"] == "object"
    assert tool_parameters_schema({"type": "string"}) is None
    assert tool_parameters_schema({"type": ["object", "null"]}) is None
    assert tool_parameters_schema(None) is None
    run = str(uuid.uuid4())
    assert workflow_tool_child_run_id(run, "c1") == workflow_tool_child_run_id(run, "c1")
    assert workflow_tool_child_run_id(run, "c1") != workflow_tool_child_run_id(run, "c2")


def test_implied_permissions_list_the_workflows():
    report = implied_permissions(_spec(workflow_tools=[{"workflow_id": W1}, {"workflow_id": W2, "version": 3}]), "agent")
    assert [(w.workflow_id, w.version) for w in report.permissions.workflows] == [(W1, None), (W2, 3)]


def _allowlist():
    return Allowlist(
        models=(AllowlistModel(id="test:echo", provider="test"),), default_model="test:echo",
        workflows=(AllowlistWorkflow(id="refund", row_id=W1, name="Refund", published_version=1),),
    )


def test_the_architect_may_only_name_offered_workflows():
    spec = ArchitectAgentSpec(name="A", instructions="i", model="test:echo",
                              workflow_tools=[{"workflow": "refund", "mode": "background"}])
    for name in ("refund", W1):  # the offered id, or the row id a stored definition carries
        named = spec.model_copy(update={"workflow_tools": (spec.workflow_tools[0].model_copy(update={"workflow": name}),)})
        compiled = compile_agent(named, _allowlist())
        assert compiled.model_dump(mode="json")["workflow_tools"] == [{"workflow_id": W1, "mode": "background"}]
    other = spec.model_copy(update={"workflow_tools": (spec.workflow_tools[0].model_copy(update={"workflow": W2}),)})
    with pytest.raises(ValueError, match="workflow_not_allowed"):
        compile_agent(other, _allowlist())
    cleaned, dropped = filter_draft(other, _allowlist())
    assert cleaned.workflow_tools == () and dropped == [{"kind": "workflow_tool", "id": W2}]
    assert "workflow_tools" in drafter_output_schema()["properties"]
