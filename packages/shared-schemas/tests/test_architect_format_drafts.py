"""The drafter, the draft filter and the todo guard know the new workflow step kinds (P1 of the import design)."""

import json

from eap_schemas.architect import ArchitectWorkflowSpec, added_todos, compile_workflow
from eap_schemas.architect_seed import (
    ARCHITECT_INSTRUCTIONS,
    WORKFLOW_DRAFTER_INSTRUCTIONS,
    filter_workflow_draft,
    normalize_workflow_draft,
    workflow_drafter_output_schema,
)
from eap_schemas.capabilities import architect_step_kinds, platform_step_kinds
from eap_schemas.capability_gaps import known_gaps
from eap_schemas.output import OutputSpec
from test_architect_format_golden import ALLOWLIST
from test_architect_format_kinds import FOREACH, LOOP, clock, todo, wf

NEW = ("foreach", "loop", "approval", "input")


def test_the_architect_writes_every_runtime_step_kind_but_evaluate():
    assert set(platform_step_kinds()) - set(architect_step_kinds()) == {"evaluate"}
    assert "todo" not in architect_step_kinds()  # a placeholder, not something to write
    gap = next(g for g in known_gaps() if g.status == "architect_format")
    assert (gap.id, gap.entry_ids) == ("gap.architect_evaluate", ("step.evaluate",))


def test_the_drafter_schema_offers_the_new_kinds_inside_the_output_subset():
    schema = workflow_drafter_output_schema()
    OutputSpec(json_schema=schema, mode="tool")  # the subset validator accepts it
    step = schema["properties"]["steps"]["items"]
    assert set(NEW) <= set(step["properties"]["kind"]["enum"])
    for field in ("items", "max_items", "max_iterations", "continue_while", "stop_when", "body", "timeout",
                  "resume_schema", "source_node_type", "reason"):
        assert field in step["properties"], field
    assert '"$ref":' not in json.dumps(schema) and "$defs" not in schema  # every definition is inline or by hand
    assert workflow_drafter_output_schema() == schema  # deterministic
    assert "only copy" in step["description"]  # a todo is never the drafter's own


def _flat(kind, step_id, **fields):
    """A drafter answer's step: every required field present, unused ones null or empty."""
    return {"kind": kind, "id": step_id, "agent": None, "prompt": None, "tool": None, "params": {}, "branches": [],
            "duration": None, "until": None, **fields}


def test_flat_drafter_answers_become_the_restricted_format():
    answer = {"name": "Flow", "steps": [
        _flat("tool", "list", tool="clock.now"),
        _flat("foreach", "each", items="{{steps.list}}", max_items=5, body=[
            _flat("agent", "one", agent="writer", input={"item": {"$ref": "loop.each.item"}}),
            _flat("tool", "stamp", tool="clock.now", input={}),
        ]),
        _flat("loop", "again", max_iterations=3, continue_while=None,
              stop_when={"op": "eq", "left": 1, "right": 1}, state={}, carry=None, body=[_flat("tool", "tick", tool="clock.now")]),
        _flat("approval", "ok", prompt="Post it?", timeout="PT1H"),
        _flat("input", "ask", prompt="Which?", timeout="P1D", resume_schema={"type": "object"}),
        _flat("parallel", "both", branches=[
            {"id": "a", "agent": "writer", "prompt": "x"},
            {"kind": "tool", "id": "b", "agent": None, "prompt": None, "tool": "clock.now", "params": {}},
        ]),
        _flat("todo", "open_item", source_node_type="if-else", reason="condition_operator"),
    ]}
    spec = ArchitectWorkflowSpec.model_validate(normalize_workflow_draft(answer))
    assert [s.kind for s in spec.steps] == ["tool", "foreach", "loop", "approval", "input", "parallel", "todo"]
    assert [b.kind for b in spec.steps[5].branches] == ["agent", "tool"]
    compile_workflow(spec, ALLOWLIST)


def test_a_dumped_spec_survives_normalising():
    spec = wf([FOREACH, LOOP, todo(), clock("z")], input_schema={"type": "object"})
    assert ArchitectWorkflowSpec.model_validate(normalize_workflow_draft(spec.model_dump(mode="json"))) == spec


def test_the_filter_reaches_into_bodies_and_branches():
    ghost = {"kind": "agent", "id": "ghost_step", "agent": "ghost", "prompt": "x"}
    spec = wf([
        {"kind": "foreach", "id": "each", "items": "{{input}}", "max_items": 2,
         "body": {"start": "ghost_step", "steps": [ghost, clock("kept")]}},
        {"kind": "foreach", "id": "empty", "items": "{{input}}", "max_items": 2, "body": {"steps": [
            {"kind": "tool", "id": "shell", "tool": "shell.run"}]}},
        {"kind": "parallel", "id": "p", "branches": [clock("only"), {"id": "g2", "agent": "ghost", "prompt": "x"}]},
        {"kind": "approval", "id": "ok", "prompt": "?", "timeout": 5},
    ])
    cleaned, dropped = filter_workflow_draft(spec, ALLOWLIST)
    assert [(s.kind, s.id) for s in cleaned.steps] == [("foreach", "each"), ("tool", "only"), ("approval", "ok")]
    assert [s.id for s in cleaned.steps[0].body.steps] == ["kept"] and cleaned.steps[0].body.start is None
    assert [(d["kind"], d["id"]) for d in dropped] == [
        ("agent", "ghost"), ("tool", "shell.run"), ("step", "empty"), ("agent", "ghost")]


def test_the_drafter_keeps_a_todo_of_the_current_definition_and_writes_none():
    current = wf([todo("old"), clock("z")])
    answer = wf([todo("old"), todo("invented"), todo("old2", reason="js_expression"), clock("z")])
    cleaned, dropped = filter_workflow_draft(answer, ALLOWLIST, current)
    assert [s.id for s in cleaned.steps] == ["old", "z"]
    assert dropped == [{"kind": "todo", "id": "invented"}, {"kind": "todo", "id": "old2"}]
    fresh, none_kept = filter_workflow_draft(current, ALLOWLIST)
    assert [s.id for s in fresh.steps] == ["z"] and none_kept == [{"kind": "todo", "id": "old"}]


def test_added_todos_names_the_placeholders_a_save_would_introduce():
    def stored(*steps):
        return compile_workflow(wf(list(steps)), ALLOWLIST).model_dump(mode="json")

    loop = {"kind": "foreach", "id": "each", "items": "{{input}}", "max_items": 2, "body": {"steps": [todo("deep")]}}
    old = stored(todo("kept"), loop, clock("z"))
    assert added_todos(old, old) == []
    assert added_todos(stored(todo("kept"), clock("z")), old) == []  # removing one adds none
    assert added_todos(old, None) == ["kept", "deep"]
    changed = stored(todo("kept", reason="js_expression"), loop, todo("more"), clock("z"))
    assert added_todos(changed, old) == ["kept", "more"]


def test_the_seeds_describe_the_new_kinds_and_the_todo_rule():
    flat = " ".join(ARCHITECT_INSTRUCTIONS.split())
    for word in ("foreach", "loop", "approval", "input steps", "todo"):
        assert word in flat, word
    assert "no foreach" not in flat and "never write a new todo step" in flat
    drafter = " ".join(WORKFLOW_DRAFTER_INSTRUCTIONS.split())
    for word in ('"foreach"', '"loop"', '"approval"', '"input"', "todo"):
        assert word in drafter, word
    assert "no loops" not in drafter
