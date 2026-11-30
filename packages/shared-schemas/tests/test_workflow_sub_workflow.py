"""The `workflow` step: runs another published workflow as a child run."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from eap_schemas.workflows import (
    SubWorkflowStep,
    WorkflowSpec,
    iter_refs,
    static_execution_bound,
    sub_workflow_refs,
)

CHILD = str(uuid.uuid4())
OTHER = str(uuid.uuid4())


def _sub(sid="call", workflow_id=CHILD, **extra):
    return {"id": sid, "type": "workflow", "workflow_id": workflow_id, "input": {"q": {"$ref": "input.q"}}, **extra}


def _spec(*steps, start=None):
    return {"name": "Parent", "input_schema": {"type": "object"}, "start": start or steps[0]["id"], "steps": list(steps)}


def test_step_parses_with_defaults_and_reads_its_input_refs():
    spec = WorkflowSpec.model_validate(_spec(_sub()))
    step = spec.steps[0]
    assert isinstance(step, SubWorkflowStep)
    assert step.version is None and step.on_error == "fail"
    assert iter_refs(step) == ["input.q"]
    assert static_execution_bound(spec) == 1
    dumped = spec.model_dump(mode="json")["steps"][0]
    assert dumped == {"id": "call", "type": "workflow", "workflow_id": CHILD, "version": None,
                      "input": {"q": {"$ref": "input.q"}}, "next": None}


def test_on_error_continue_is_kept_in_the_dump():
    spec = WorkflowSpec.model_validate(_spec(_sub(on_error="continue", version=3)))
    dumped = spec.model_dump(mode="json")["steps"][0]
    assert dumped["on_error"] == "continue" and dumped["version"] == 3


@pytest.mark.parametrize("bad", [{"version": 0}, {"workflow_id": "not-a-uuid"}, {"draft": True}, {"on_error": "ignore"}])
def test_rejected_fields(bad):
    with pytest.raises(ValidationError):
        WorkflowSpec.model_validate(_spec(_sub(**bad)))


def test_output_is_readable_by_a_later_step():
    spec = WorkflowSpec.model_validate(_spec(
        _sub(next="use"),
        {"id": "use", "type": "tool", "tool_id": "workflow.return", "input": {"v": {"$ref": "steps.call.output.answer"}}},
    ))
    assert spec.steps[0].id == "call"


def test_allowed_in_foreach_loop_and_parallel():
    foreach = {"id": "each", "type": "foreach", "items": {"$ref": "input.items"}, "max_items": 3, "concurrency": 2,
               "body": {"start": "item", "steps": [
                   {"id": "item", "type": "workflow", "workflow_id": CHILD, "input": {"q": {"$ref": "loop.each.item"}}}]},
               "next": "fork"}
    fork = {"id": "fork", "type": "parallel", "branches": ["left", "right"], "join": "done"}
    spec = WorkflowSpec.model_validate(_spec(
        foreach, fork, _sub("left"), _sub("right", OTHER), _sub("done"), start="each",
    ))
    assert static_execution_bound(spec) == 1 + 3 + 1 + 3


def test_sub_workflow_refs_lists_every_depth():
    foreach = {"id": "each", "type": "foreach", "items": {"$ref": "input.items"}, "max_items": 2,
               "body": {"start": "item", "steps": [
                   {"id": "item", "type": "workflow", "workflow_id": OTHER, "version": 2}]},
               "next": "call"}
    spec = WorkflowSpec.model_validate(_spec(foreach, _sub()))
    assert [(s.id, str(s.workflow_id), s.version) for s in sub_workflow_refs(spec)] == [
        ("item", OTHER, 2), ("call", CHILD, None),
    ]
