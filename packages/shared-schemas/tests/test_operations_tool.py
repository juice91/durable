"""The `operations.propose` capability's declaration and the agent spec's `operations` section."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from eap_schemas import AgentSpec, canonical_spec_hash
from eap_schemas.architect import is_denied_tool
from eap_schemas.operations import MAX_WHY_CHARS, OPERATIONS_TOOL_ID, PROPOSE_TOOL
from eap_schemas.tools import TOOL_DECLARATIONS, OperationsProposeInput

BASE = {"name": "Hash probe", "instructions": "Be brief.", "model": {"provider": "test", "name": "echo"}, "tools": ["clock.now"]}


def test_declaration_exists_and_is_agent_only():
    declaration = TOOL_DECLARATIONS[OPERATIONS_TOOL_ID]
    assert declaration.usable_in == "agent" and declaration.category == "workflow"
    assert declaration.input_model is OperationsProposeInput
    assert "only propose" in declaration.description and "person" in declaration.description
    assert declaration.side_effect is False  # the change is made by an approver's request, never by the tool
    assert OPERATIONS_TOOL_ID.replace(".", "__") == PROPOSE_TOOL  # the model-facing name
    schema = declaration.input_json_schema()
    assert set(schema["required"]) == {"operation", "args", "why"} and schema["additionalProperties"] is False


def test_why_is_bounded_and_unknown_keys_are_refused():
    ok = {"operation": "run.cancel", "args": {}, "why": "x" * MAX_WHY_CHARS}
    assert OperationsProposeInput.model_validate(ok).why == "x" * MAX_WHY_CHARS
    with pytest.raises(ValidationError):
        OperationsProposeInput.model_validate({**ok, "why": "x" * (MAX_WHY_CHARS + 1)})
    with pytest.raises(ValidationError):
        OperationsProposeInput.model_validate({**ok, "extra": 1})


def test_default_spec_json_is_unchanged():
    spec = AgentSpec.model_validate(BASE)
    assert "operations" not in spec.model_dump(mode="json")
    # The hash an agent without the section had before the section existed (computed on the build before this one).
    assert canonical_spec_hash(spec) == "2ecab1b78a085d86853a7e4219c616f9503bf4aa4180cd95d06e211fde6a60e8"
    assert canonical_spec_hash(AgentSpec.model_validate({**BASE, "operations": {}})) == canonical_spec_hash(spec)


def test_allow_list_is_validated():
    spec = AgentSpec.model_validate({**BASE, "operations": {"allow": ["agent.*", "run.cancel", "kb.delete"]}})
    assert spec.model_dump(mode="json")["operations"] == {"allow": ["agent.*", "run.cancel", "kb.delete"]}
    assert AgentSpec.model_validate({**BASE, "operations": {"allow": []}}).model_dump(mode="json")["operations"] == {"allow": []}
    for bad in (["Agent.publish"], ["publish"], ["agent.publish "], ["agent.*.x"], [""], ["a.b", "a.b"], ["x.y"] * 2):
        with pytest.raises(ValidationError):
            AgentSpec.model_validate({**BASE, "operations": {"allow": bad}})
    with pytest.raises(ValidationError):
        AgentSpec.model_validate({**BASE, "operations": {"allow": [f"op.{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(51)]}})
    with pytest.raises(ValidationError):
        AgentSpec.model_validate({**BASE, "operations": {"surprise": True}})


def test_the_architect_cannot_grant_it():
    assert is_denied_tool(OPERATIONS_TOOL_ID)
    # A tenant whose deployment allows it still does not offer it to a created agent: the compiled allowlist skips it.
    from eap_schemas.architect import ARCHITECT_DENIED_TOOL_PREFIXES

    assert "operations." in ARCHITECT_DENIED_TOOL_PREFIXES


def test_no_agent_or_workflow_tool_may_take_the_capabilitys_names():
    clash = {"agent_id": "00000000-0000-0000-0000-0000000000a1", "name": "operations__find"}
    with pytest.raises(ValidationError, match="used by the operations capability"):
        AgentSpec.model_validate({**BASE, "tools": ["clock.now", OPERATIONS_TOOL_ID], "agent_tools": [clash]})
    # Without the capability the name is free, as before.
    assert AgentSpec.model_validate({**BASE, "agent_tools": [clash]}).agent_tools[0].name == "operations__find"
