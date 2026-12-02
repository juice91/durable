"""The Architect workflow format's loop, approval, input, parallel-branch and todo kinds (P1 of the import design)."""

import json

import pytest
from pydantic import ValidationError

from eap_schemas.architect import (
    TODO_REASONS,
    AllowlistTool,
    ArchitectWorkflowSpec,
    compile_workflow,
)
from eap_schemas.workflows import (
    MAX_STEPS,
    TODO_TOOL_ID,
    ApprovalStep,
    ForeachStep,
    InputStep,
    LoopStep,
    ParallelStep,
    SleepStep,
    SubWorkflowStep,
    ToolStep,
    WorkflowSpec,
)
from test_architect_format_golden import ALLOWLIST, REVIEWER


def wf(steps, **over) -> ArchitectWorkflowSpec:
    return ArchitectWorkflowSpec(**{"name": "Flow", "steps": steps, **over})


def build(steps, **over) -> WorkflowSpec:
    return compile_workflow(wf(steps, **over), ALLOWLIST)


def agent(step_id, prompt="{{input}}", **extra):
    return {"kind": "agent", "id": step_id, "agent": "writer", "prompt": prompt, **extra}


def clock(step_id, **extra):
    return {"kind": "tool", "id": step_id, "tool": "clock.now", **extra}


def todo(step_id="open_item", **extra):
    return {"kind": "todo", "id": step_id, "source_node_type": "n8n-nodes-base.code", "reason": "code_node", **extra}


FOREACH = {
    "kind": "foreach", "id": "each", "items": {"$ref": "input.tickets"}, "max_items": 20, "concurrency": 4,
    "on_item_error": "collect", "body": {"steps": [
        {"kind": "agent", "id": "triage", "agent": "writer", "input": {"title": {"$ref": "loop.each.item.title"}}},
        clock("stamp"),
    ]},
}
LOOP = {
    "kind": "loop", "id": "refine", "max_iterations": 3, "on_max_iterations": "exit",
    "until": {"op": "eq", "left": {"$ref": "steps.judge.output"}, "right": "good"},
    "state": {"draft": {"$ref": "input.input"}}, "carry": {"draft": {"$ref": "steps.write.output"}},
    "body": {"steps": [
        {"kind": "agent", "id": "write", "agent": "writer", "input": {"draft": {"$ref": "loop.refine.state.draft"}}},
        agent("judge", "{{previous}}"),
    ]},
}


def test_foreach_compiles_to_the_platform_step_with_its_body():
    spec = build([FOREACH, clock("after", params={"note": "{{previous}}"})],
                 input_schema={"type": "object", "properties": {"tickets": {"type": "array"}}})
    each, after = spec.steps
    assert isinstance(each, ForeachStep) and each.next == "after"
    assert (each.max_items, each.concurrency, each.on_item_error) == (20, 4, "collect")
    assert each.items == {"$ref": "input.tickets"}
    assert each.body.start == "triage" and [s.id for s in each.body.steps] == ["triage", "stamp"]
    assert each.body.steps[0].next == "stamp" and each.body.steps[1].next is None  # the last body step ends it
    assert after.input == {"note": {"$ref": "steps.each.output"}}


def test_foreach_items_may_be_a_placeholder_of_an_earlier_step():
    spec = build([clock("list"), {**FOREACH, "items": "{{steps.list}}", "body": {"steps": [clock("one")]}}])
    assert spec.steps[1].items == {"$ref": "steps.list.output"}


def test_loop_compiles_its_condition_state_and_carry():
    spec = build([LOOP])
    loop = spec.steps[0]
    assert isinstance(loop, LoopStep) and loop.max_iterations == 3 and loop.on_max_iterations == "exit"
    assert loop.until is not None and loop.while_ is None
    assert loop.carry == {"draft": {"$ref": "steps.write.output"}}
    assert loop.body.steps[1].input == {"prompt": {"$ref": "steps.write.output"}}  # {{previous}} inside the body


def test_a_while_loop_keeps_its_name_through_a_dump():
    spec = wf([{
        "kind": "loop", "id": "poll", "max_iterations": 2, "while": {"op": "eq", "left": 1, "right": 1},
        "body": {"steps": [clock("tick")]},
    }])
    dumped = spec.model_dump(mode="json")
    assert "while" in dumped["steps"][0] and "while_" not in dumped["steps"][0]
    assert ArchitectWorkflowSpec.model_validate(dumped) == spec


def test_a_loop_needs_exactly_one_condition():
    for extra in ({}, {"while": {"op": "eq", "left": 1, "right": 1}, "until": {"op": "eq", "left": 1, "right": 1}}):
        with pytest.raises(ValueError, match="workflow_invalid.*exactly one of"):
            build([{"kind": "loop", "id": "l", "max_iterations": 2, "body": {"steps": [clock("t")]}, **extra}])


def test_loops_nest_two_deep_and_no_further():
    inner = {"kind": "foreach", "id": "inner", "items": {"$ref": "loop.outer.item"}, "max_items": 2,
             "body": {"steps": [clock("leaf")]}}
    spec = build([{"kind": "foreach", "id": "outer", "items": "{{input}}", "max_items": 2,
                   "body": {"steps": [inner]}}])
    assert isinstance(spec.steps[0].body.steps[0], ForeachStep)
    third = {**inner, "body": {"steps": [{**inner, "id": "third"}]}}
    with pytest.raises(ValidationError):
        wf([{"kind": "foreach", "id": "outer", "items": "{{input}}", "max_items": 2, "body": {"steps": [third]}}])


@pytest.mark.parametrize("step", [
    {"kind": "approval", "id": "ok", "prompt": "Go?", "timeout": 60},
    {"kind": "parallel", "id": "p", "branches": [clock("a"), clock("b")]},
])
def test_a_loop_body_takes_no_approval_or_parallel_step(step):
    with pytest.raises(ValidationError):
        wf([{"kind": "foreach", "id": "each", "items": "{{input}}", "max_items": 2, "body": {"steps": [step]}}])


def test_body_steps_obey_the_allowlist_and_are_counted_and_unique():
    ghost = {"kind": "agent", "id": "g", "agent": "ghost", "prompt": "x"}
    body = lambda steps: {"kind": "foreach", "id": "each", "items": "{{input}}", "max_items": 2,  # noqa: E731
                          "body": {"steps": steps}}
    with pytest.raises(ValueError, match="agent_not_allowed: ghost"):
        build([body([ghost])])
    with pytest.raises(ValueError, match="tool_not_allowed: shell.run"):
        build([body([{"kind": "tool", "id": "s", "tool": "shell.run"}])])
    with pytest.raises(ValidationError, match="duplicate step id: s0"):
        wf([clock("s0"), body([clock("s0")])])
    with pytest.raises(ValidationError, match=f"at most {MAX_STEPS} steps"):
        wf([body([clock(f"s{i}") for i in range(MAX_STEPS)])])
    with pytest.raises(ValueError, match="unknown_placeholder"):
        build([body([clock("a", params={"n": "{{steps.later}}"}), clock("later")])])


def test_an_unreachable_body_step_is_the_platform_refusal():
    with pytest.raises(ValueError, match="workflow_invalid.*not reachable"):  # "end" ends the iteration after "a"
        build([{"kind": "foreach", "id": "each", "items": "{{input}}", "max_items": 2, "body": {"steps": [
            clock("a", next="end"), clock("b")]}}])


def test_a_body_may_start_somewhere_else_than_its_first_step():
    spec = build([{"kind": "foreach", "id": "each", "items": "{{input}}", "max_items": 2, "body": {
        "start": "b", "steps": [clock("a", next="end"), clock("b", next="a")]}}])
    assert spec.steps[0].body.start == "b"


def test_approval_compiles_and_leaves_previous_on_the_step_before_it():
    spec = build([
        agent("draft"),
        {"kind": "approval", "id": "ok", "prompt": "Publish?", "timeout": "PT1H", "on_timeout": "continue",
         "timeout_next": "late"},
        clock("post", params={"text": "{{previous}}"}, next="end"),
        clock("late"),
    ])
    ok = spec.steps[1]
    assert isinstance(ok, ApprovalStep) and ok.next == "post" and ok.timeout == "PT1H"
    assert (ok.on_timeout, ok.timeout_next) == ("continue", "late")
    assert spec.steps[2].input == {"text": {"$ref": "steps.draft.output"}}


def test_input_compiles_with_its_schema_and_default_and_is_previous():
    schema = {"type": "object", "properties": {"go": {"type": "boolean"}}, "required": ["go"]}
    spec = build([
        {"kind": "input", "id": "ask", "prompt": "Go?", "deadline": "{{input}}", "resume_schema": schema,
         "on_timeout": "default", "default_data": {"go": False}},
        clock("act", params={"x": "{{previous}}"}),
    ])
    ask = spec.steps[0]
    assert isinstance(ask, InputStep) and ask.resume_schema == schema and ask.default_data == {"go": False}
    assert ask.deadline == {"$ref": "input.input"} and spec.steps[1].input == {"x": {"$ref": "steps.ask.output"}}


@pytest.mark.parametrize("over, message", [
    ({}, "exactly one of timeout and deadline"),
    ({"timeout": 60, "deadline": "2026-12-01T00:00:00Z"}, "exactly one of timeout and deadline"),
])
def test_a_wait_for_a_person_states_when_it_ends(over, message):
    with pytest.raises(ValidationError, match=message):
        wf([{"kind": "approval", "id": "ok", "prompt": "Go?", **over}])


def test_a_wrong_wait_is_the_platform_refusal():
    with pytest.raises(ValueError, match="workflow_invalid.*timeout_next"):
        build([{"kind": "approval", "id": "ok", "prompt": "Go?", "timeout": 60, "on_timeout": "continue"}])


def test_parallel_branches_may_be_tool_workflow_sleep_and_agent_steps():
    spec = build([
        {"kind": "parallel", "id": "p", "branches": [
            {"id": "a", "agent": "reviewer", "input": {"x": 1}},
            clock("t"),
            {"kind": "workflow", "id": "w", "workflow": "child"},
            {"kind": "sleep", "id": "s", "duration": "PT1M"},
        ]},
        clock("after"),
    ])
    parallel, a, t, w, s, after = spec.steps
    assert isinstance(parallel, ParallelStep) and parallel.branches == ("a", "t", "w", "s") and parallel.join == "after"
    assert str(a.agent_id) == REVIEWER and a.input == {"x": 1}
    assert isinstance(t, ToolStep) and isinstance(w, SubWorkflowStep) and isinstance(s, SleepStep)
    assert all(step.next is None for step in (a, t, w, s))


@pytest.mark.parametrize("branch", [
    {"kind": "branch", "id": "x", "cases": [{"when": {"op": "eq", "left": 1, "right": 1}, "next": "after"}],
     "default": "after"},
    {"kind": "foreach", "id": "x", "items": "{{input}}", "max_items": 2, "body": {"steps": [clock("y")]}},
    {"kind": "approval", "id": "x", "prompt": "?", "timeout": 5},
])
def test_a_parallel_branch_takes_one_plain_step(branch):
    with pytest.raises(ValidationError):
        wf([{"kind": "parallel", "id": "p", "branches": [clock("a"), branch]}, clock("after")])


@pytest.mark.parametrize("extra", [{"next": "after"}, {"next": "end"}])
def test_a_parallel_branch_ends_at_the_join(extra):
    with pytest.raises(ValueError, match="branch_next_not_allowed: a"):
        build([{"kind": "parallel", "id": "p", "branches": [clock("a", **extra), clock("b")]}, clock("after")])


def test_todo_compiles_to_the_placeholder_tool_step():
    spec = build([agent("draft"), todo(), clock("after", params={"x": "{{previous}}"})])
    step = spec.steps[1]
    assert isinstance(step, ToolStep) and step.tool_id == TODO_TOOL_ID and step.next == "after"
    assert step.input == {"source_node_type": "n8n-nodes-base.code", "reason": "code_node"}
    assert spec.steps[2].input == {"x": {"$ref": "steps.open_item.output"}}


def test_todo_is_the_only_way_to_the_placeholder_tool():
    forged = ALLOWLIST.model_copy(update={"tools": (AllowlistTool(id=TODO_TOOL_ID, title="t", description="d"),)})
    with pytest.raises(ValueError, match=f"tool_not_allowed: {TODO_TOOL_ID}"):
        compile_workflow(wf([{"kind": "tool", "id": "s", "tool": TODO_TOOL_ID}]), forged)


@pytest.mark.parametrize("extra", [
    {"reason": "because"}, {"source_node_type": "a {{input}} b"}, {"source_node_type": ""},
    {"source_node_type": "x" * 101}, {"source_node_type": "secret:token"}, {"note": "text"},
])
def test_todo_holds_a_node_type_and_a_fixed_reason_only(extra):
    assert "code_node" in TODO_REASONS
    with pytest.raises(ValidationError):
        wf([todo(**extra)])


EVERY_KIND = [
    agent("draft"), todo(), FOREACH, LOOP,
    {"kind": "approval", "id": "ok", "prompt": "Go?", "timeout": 60},
    {"kind": "input", "id": "ask", "prompt": "?", "timeout": 60, "resume_schema": {"type": "object"}},
    {"kind": "parallel", "id": "p", "branches": [clock("a"), todo("b")]},
    clock("end_step"),
]


def test_every_kind_round_trips_through_a_dump_and_a_stored_spec():
    source = wf(EVERY_KIND, input_schema={"type": "object", "properties": {"tickets": {}, "input": {}}})
    again = ArchitectWorkflowSpec.model_validate(json.loads(source.model_dump_json()))
    assert again == source
    compiled = compile_workflow(source, ALLOWLIST)
    stored = WorkflowSpec.model_validate(compiled.model_dump(mode="json"))  # what a save writes and a read returns
    assert stored == compiled and compile_workflow(again, ALLOWLIST) == compiled


def test_the_tool_argument_schema_is_not_recursive():
    """A model provider reads the format as a tool's argument schema; a self-referencing one is refused by some."""
    schema = ArchitectWorkflowSpec.model_json_schema()
    defs = schema["$defs"]

    def walk(node, seen):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if ref:
                name = ref.rsplit("/", 1)[-1]
                assert name not in seen, f"recursive schema through {name}"
                walk(defs[name], seen | {name})
            for key, value in node.items():
                if key not in ("$defs", "$ref", "discriminator"):
                    walk(value, seen)
        elif isinstance(node, list):
            for value in node:
                walk(value, seen)

    walk(schema, frozenset())
