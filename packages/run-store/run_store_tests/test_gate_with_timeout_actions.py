"""A waiting step is a human gate only when nothing but a person lets the run go on."""

import pytest

from eap_run_store.external_access import workflow_effects
from eap_schemas.workflows import WorkflowSpec

FORM = {"type": "object", "properties": {}}


def effects(**wait):
    steps = [
        {"id": "gate", "prompt": "ok?", "timeout": "P1D", "next": "post", **wait},
        {"id": "post", "type": "tool", "tool_id": "tickets.create", "input": {"title": "x"}},
    ]
    spec = WorkflowSpec.model_validate(
        {"name": "g", "input_schema": {"type": "object"}, "start": "gate", "steps": steps}
    )
    return workflow_effects(None, "t", spec)  # no agent step: nothing is read


@pytest.mark.parametrize("wait", [
    {"type": "approval"}, {"type": "approval", "on_timeout": "reject"},
    {"type": "input", "resume_schema": FORM},
])
def test_a_wait_that_only_a_person_can_pass_is_a_gate(wait):
    found = effects(**wait)
    assert found.side_effects and found.has_gate


@pytest.mark.parametrize("wait", [
    {"type": "approval", "on_timeout": "approve"},
    {"type": "approval", "on_timeout": "continue", "timeout_next": "post"},
    {"type": "input", "resume_schema": FORM, "on_timeout": "continue", "timeout_next": "post"},
    {"type": "input", "resume_schema": FORM, "on_timeout": "default", "default_data": {}},
])
def test_a_wait_that_passes_by_itself_is_not_a_gate(wait):
    assert effects(**wait).has_gate is False
