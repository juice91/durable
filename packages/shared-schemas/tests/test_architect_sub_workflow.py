"""The Architect's `workflow` step: run another published workflow of the allowlist as a step."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from eap_schemas.architect import Allowlist, AllowlistWorkflow, ArchitectWorkflowSpec, compile_workflow
from eap_schemas.architect_seed import ARCHITECT_INSTRUCTIONS, filter_workflow_draft
from eap_schemas.capabilities import architect_step_kinds

ROW = str(uuid.uuid4())
ALLOW = Allowlist(workflows=(AllowlistWorkflow(
    id="news-fetch", name="News fetch", published_version=3, row_id=ROW,
    input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
),))


def _spec(**step):
    return ArchitectWorkflowSpec.model_validate({
        "name": "Daily", "steps": [{"kind": "workflow", "id": "collect", "workflow": "news-fetch", **step}],
    })


def test_it_compiles_to_a_sub_workflow_step_with_placeholders():
    compiled = compile_workflow(_spec(params={"q": "{{input}}"}, on_error="continue", version=2), ALLOW)
    (step,) = compiled.steps
    assert step.type == "workflow" and str(step.workflow_id) == ROW and step.version == 2
    assert step.input == {"q": {"$ref": "input.input"}} and step.on_error == "continue"
    (unpinned,) = compile_workflow(_spec(), ALLOW).steps
    assert unpinned.version is None and unpinned.input == {}


def test_a_workflow_outside_the_allowlist_is_refused():
    with pytest.raises(ValueError, match="workflow_not_allowed: other"):
        compile_workflow(ArchitectWorkflowSpec.model_validate(
            {"name": "x", "steps": [{"kind": "workflow", "id": "a", "workflow": "other"}]}), ALLOW)


def test_the_row_id_never_reaches_the_model_and_the_input_schema_does():
    dumped = ALLOW.model_dump()["workflows"][0]
    assert "row_id" not in dumped and dumped["input_schema"]["properties"] == {"q": {"type": "string"}}


def test_the_draft_filter_drops_an_unknown_workflow_step():
    spec = ArchitectWorkflowSpec.model_validate({"name": "x", "steps": [
        {"kind": "workflow", "id": "a", "workflow": "news-fetch"}, {"kind": "workflow", "id": "b", "workflow": "gone"},
    ]})
    cleaned, dropped = filter_workflow_draft(spec, ALLOW)
    assert [s.id for s in cleaned.steps] == ["a"] and dropped == [{"kind": "workflow", "id": "gone"}]


def test_the_kind_is_writable_and_the_instructions_know_it():
    assert "workflow" in architect_step_kinds()
    assert "workflow step" in ARCHITECT_INSTRUCTIONS
    with pytest.raises(ValidationError):
        _spec(version=0)
