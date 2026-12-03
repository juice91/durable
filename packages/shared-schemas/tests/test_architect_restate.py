"""`restate_workflow`: a stored workflow draft back in the Architect's restricted format, which the page's form edits.
The rule is lossless or refused: what comes back compiles to the stored draft again."""

import uuid

import pytest

from eap_schemas.architect import ArchitectWorkflowSpec, compile_workflow
from eap_schemas.architect_restate import restate_workflow
from eap_schemas.workflows import WorkflowSpec
from test_architect_format_golden import ALLOWLIST, CHILD, DRAFTS, REVIEWER, WRITER
from test_architect_format_kinds import EVERY_KIND

AGENTS = {WRITER: "writer", REVIEWER: "reviewer"}
WORKFLOWS = {CHILD: "child"}


def compiled(draft: dict) -> dict:
    return compile_workflow(ArchitectWorkflowSpec.model_validate(draft), ALLOWLIST).model_dump(mode="json")


def restated(stored: dict) -> dict:
    return restate_workflow(stored, slug="flow", agents=AGENTS, workflows=WORKFLOWS)


KINDS = {"name": "Flow", "input_schema": {"type": "object", "properties": {"tickets": {}, "input": {}}},
         "steps": EVERY_KIND}


@pytest.mark.parametrize("draft", [*DRAFTS.values(), KINDS], ids=[*DRAFTS, "every_kind"])
def test_a_compiled_draft_is_restated_and_compiles_to_the_same_draft(draft):
    stored = compiled(draft)
    again = restated(stored)
    assert again["id"] == "flow"
    assert compile_workflow(ArchitectWorkflowSpec.model_validate(again), ALLOWLIST, stored).model_dump(
        mode="json") == stored


def test_prompts_params_and_the_default_input_come_back_as_the_form_writes_them():
    again = restated(compiled(DRAFTS["chain"]))
    assert again["input_description"] == "The text to work on." and "input_schema" not in again
    assert [(s["kind"], s["id"]) for s in again["steps"]] == [("agent", "draft"), ("agent", "review"), ("tool", "stamp")]
    draft, review, stamp = again["steps"]
    assert (draft["agent"], draft["prompt"]) == ("writer", "{{input}}")
    assert (review["agent"], review["prompt"]) == ("reviewer", "Check this: {{previous}}")
    assert stamp["params"] == {"note": "{{steps.draft}}", "n": 1}
    assert not any("next" in step for step in again["steps"])


def test_a_custom_input_schema_end_and_the_run_limit_are_kept():
    again = restated(compiled(DRAFTS["branch_and_return"]))
    assert again["input_schema"]["properties"] == {"dry": {"type": "boolean"}}
    assert again["max_run_duration"] == "PT2H"
    steps = {s["id"]: s for s in again["steps"]}
    assert steps["shape"]["next"] == "end" and "next" not in steps["ret_failed"]


def test_an_agent_input_that_no_prompt_writes_stays_an_input_object():
    stored = compiled({"name": "n", "steps": [
        {"kind": "agent", "id": "a", "agent": "writer", "input": {"topic": "x", "n": 2}}]})
    assert restated(stored)["steps"][0]["input"] == {"topic": "x", "n": 2}


def test_a_branch_without_a_kind_in_the_format_comes_back_with_one():
    again = restated(compiled(DRAFTS["parallel"]))
    assert [b["kind"] for b in again["steps"][0]["branches"]] == ["agent", "agent"]


def test_a_step_listed_after_the_start_is_moved_first():
    stored = compiled(DRAFTS["chain"])
    stored["steps"] = [stored["steps"][1], stored["steps"][2], stored["steps"][0]]
    again = restated(stored)
    assert [s["id"] for s in again["steps"]][0] == "draft"


def test_permissions_and_other_limits_stay_the_drafts_through_a_restate_and_compile():
    stored = compiled(DRAFTS["chain"])
    stored["limits"] = {"max_cost_usd": "2"}
    stored["permissions"] = {"secrets": ["example-token"]}
    stored = WorkflowSpec.model_validate(stored).model_dump(mode="json")
    again = ArchitectWorkflowSpec.model_validate(restated(stored))
    saved = compile_workflow(again, ALLOWLIST, stored).model_dump(mode="json")
    assert saved == stored


def test_a_stated_run_limit_replaces_the_drafts_and_clearing_it_keeps_the_cost_cap():
    stored = compiled(DRAFTS["branch_and_return"])
    stored["limits"] = {"max_cost_usd": "2", "max_run_duration": "PT2H"}
    stored = WorkflowSpec.model_validate(stored).model_dump(mode="json")
    again = restated(stored)
    del again["max_run_duration"]
    saved = compile_workflow(ArchitectWorkflowSpec.model_validate(again), ALLOWLIST, stored)
    assert saved.limits is not None and saved.limits.max_run_duration is None and saved.limits.max_cost_usd == 2


@pytest.mark.parametrize("change", [
    lambda s: s["steps"][0].update(version=3),  # a pinned agent version
    lambda s: s["steps"][0].update(agent_id=str(uuid.uuid4())),  # an agent the Architect has no id for
], ids=["pinned_version", "unknown_agent"])
def test_what_the_format_cannot_say_is_refused_not_dropped(change):
    stored = compiled(DRAFTS["chain"])
    change(stored)
    with pytest.raises(ValueError, match="^not_editable: .*draft"):
        restated(stored)


def test_a_draft_that_is_not_a_workflow_is_refused():
    with pytest.raises(ValueError, match="^not_editable: "):
        restated({"name": "x"})
