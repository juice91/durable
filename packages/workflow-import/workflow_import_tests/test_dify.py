"""One synthetic fixture per row of the design's Dify mapping."""

import copy

import pytest

from eap_schemas.workflows import (
    TODO_TOOL_ID,
    AgentStep,
    BranchStep,
    ForeachStep,
    InputStep,
    LoopStep,
    walk_steps,
)
from workflow_import_tests.builders import codes, compiled, dify, dnode, run, warned


def only(spec, kind):
    found = [s for _, s in walk_steps(spec.steps) if isinstance(s, kind)]
    assert len(found) == 1, [s.type for _, s in walk_steps(spec.steps)]
    return found[0]


def start(*variables):
    return dnode("s", "start", variables=list(variables) or [{"variable": "q", "type": "text-input", "required": True}])


def llm(node_id="m", user="{{#s.q#}}", system="Be brief.", **data):
    prompt = [{"role": "system", "text": system}, {"role": "user", "text": user}]
    return dnode(node_id, "llm", model={"name": "source-model", "provider": "p"}, prompt_template=prompt, **data)


def end(selector=("m", "text"), node_id="e"):
    return dnode(node_id, "end", outputs=[{"variable": "answer", "value_selector": list(selector)}])


def line(*nodes, mode="workflow"):
    return dify(list(nodes), [(a["id"], b["id"]) for a, b in zip(nodes, nodes[1:])], mode)


def test_start_llm_end_become_an_input_an_agent_and_a_return():
    bundle = run(line(start({"variable": "q", "type": "text-input", "required": True},
                            {"variable": "n", "type": "number"},
                            {"variable": "tone", "type": "select", "options": ["warm", "dry"]}),
                      llm(user="Question: {{#s.q#}}"), end()), "app.yml")
    spec = compiled(bundle)
    assert spec.input_schema == {"type": "object", "required": ["q"], "properties": {
        "q": {"type": "string"}, "n": {"type": "number"}, "tone": {"type": "string", "enum": ["warm", "dry"]}}}
    (agent,) = bundle.agents
    assert agent.instructions == "Be brief." and agent.model is None
    step, ret = spec.steps
    assert isinstance(step, AgentStep) and step.input == {"prompt": {"$template": "Question: {{ input.q }}"}}
    assert ret.tool_id == "workflow.return" and ret.input["value"] == {"$template": {"answer": f"{{{{ steps.{step.id}.output }}}}"}}
    assert bundle.report.outcome == "lossless" and "model_replaced" in warned(bundle)


def test_structured_output_and_parameter_extraction_become_output_schemas():
    schema = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"], "additionalProperties": False}
    bundle = run(line(start(), llm(structured_output_enabled=True, structured_output={"schema": schema}),
                      end(("m", "structured_output", "city"))))
    assert bundle.agents[0].output_schema == schema
    assert compiled(bundle).steps[1].input["value"]["$template"]["answer"].endswith(".output.city }}")
    extracted = run(line(start(), dnode("p", "parameter-extractor", query=["s", "q"], instruction="Find it",
                                        parameters=[{"name": "date", "type": "string", "required": True}]),
                         end(("p", "date"))))
    assert extracted.agents[0].output_schema["properties"] == {"date": {"type": "string"}}


def test_an_agent_node_asks_for_its_tools():
    bundle = run(line(start(), dnode("a", "agent", agent_parameters={
        "instruction": {"value": "Use tools"}, "query": {"value": "{{#s.q#}}"},
        "tools": {"value": [{"provider_name": "mailbox", "tool_name": "send"}]}}), end(("a", "text"))))
    assert only(compiled(bundle), AgentStep)
    assert [(c.kind, c.service) for c in bundle.report.required_connections] == [("mcp_server", "mailbox")]


def test_a_question_classifier_becomes_an_agent_with_an_enum_then_a_branch():
    classify = dnode("c", "question-classifier", query_variable_selector=["s", "q"],
                     classes=[{"id": "1", "name": "billing"}, {"id": "2", "name": "bug"}])
    bundle = run(dify([start(), classify, llm("x"), llm("y"), end(("x", "text"), "ex"), end(("y", "text"), "ey")],
                      [("s", "c"), ("c", "1", "x"), ("c", "2", "y"), ("x", "ex"), ("y", "ey")]))
    spec = compiled(bundle)
    schema = bundle.agents[0].output_schema
    assert schema["properties"]["category"]["enum"] == ["billing", "bug"]
    branch = only(spec, BranchStep)
    assert [c.when.right for c in branch.cases] == ["billing"] and branch.default != branch.cases[0].next


def test_if_else_becomes_a_branch():
    gate = dnode("i", "if-else", cases=[{"case_id": "true", "logical_operator": "or", "conditions": [
        {"variable_selector": ["s", "q"], "comparison_operator": "contains", "value": "a"},
        {"variable_selector": ["s", "q"], "comparison_operator": "not empty", "value": ""}]}])
    bundle = run(dify([start(), gate, llm("x"), llm("y"), end(("x", "text"), "ex"), end(("y", "text"), "ey")],
                      [("s", "i"), ("i", "true", "x"), ("i", "false", "y"), ("x", "ex"), ("y", "ey")]))
    branch = only(compiled(bundle), BranchStep)
    assert [c.op for c in branch.cases[0].when.any] == ["contains", "exists"]


def test_iteration_becomes_foreach_over_the_list():
    nodes = [start({"variable": "rows", "type": "paragraph"}),
             dnode("p", "parameter-extractor", query=["s", "rows"], parameters=[{"name": "list", "type": "array[string]"}]),
             dnode("it", "iteration", iterator_selector=["p", "list"], output_selector=["in", "text"],
                   start_node_id="itstart"),
             dnode("itstart", "iteration-start", parent="it"), llm("in", user="{{#it.item#}}") | {"parentId": "it"},
             end(("it", "output"))]
    bundle = run(dify(nodes, [("s", "p"), ("p", "it"), ("itstart", "in"), ("it", "e")]))
    loop = only(compiled(bundle), ForeachStep)
    assert loop.body.steps[0].input == {"prompt": {"$ref": f"loop.{loop.id}.item"}}
    assert loop.max_items == 100 and "per_item_bound" in warned(bundle)


def test_a_loop_becomes_a_loop_until_its_break_condition():
    nodes = [start(),
             dnode("lp", "loop", loop_count=4, logical_operator="and", start_node_id="lpstart",
                   break_conditions=[{"variable_selector": ["in", "text"], "comparison_operator": "contains",
                                      "value": "done"}]),
             dnode("lpstart", "loop-start", parent="lp"), llm("in") | {"parentId": "lp"}, end(("in", "text"))]
    bundle = run(dify(nodes, [("s", "lp"), ("lpstart", "in"), ("lp", "e")]))
    loop = only(compiled(bundle), LoopStep)
    assert loop.max_iterations == 4 and loop.until.op == "contains" and loop.on_max_iterations == "exit"


def test_an_http_request_node_with_a_key_asks_for_a_secret():
    request = dnode("h", "http-request", method="post", url="https://api.example.com/{{#s.q#}}",
                    headers="Accept:application/json\nX-Trace:abc", params="page:1",
                    body={"type": "json", "data": [{"type": "text", "value": '{"q": "{{#s.q#}}"}'}]},
                    authorization={"type": "api-key", "config": {"type": "bearer", "api_key": "sk-" + "a" * 30}})
    bundle = run(line(start(), request, end(("h", "status_code"))))
    step = compiled(bundle).steps[0]
    assert step.input["method"] == "POST" and step.input["query"] == {"page": "1"}
    assert step.input["headers"]["Authorization"].startswith("Bearer secret:import-")
    assert step.input["json"] == {"q": {"$template": "{{ input.q }}"}}
    assert compiled(bundle).steps[1].input["value"]["$template"]["answer"].endswith(".output.status }}")
    assert bundle.report.outcome == "needs_setup" and "sk-" not in bundle.model_dump_json()


def test_knowledge_retrieval_is_a_requirement_of_the_agent_that_reads_it():
    find = dnode("k", "knowledge-retrieval", query_variable_selector=["s", "q"], dataset_ids=["CANARY-dataset"])
    bundle = run(line(start(), find, llm(user="{{#s.q#}}", context={"enabled": True, "variable_selector": ["k", "result"]}),
                      end()))
    assert [c.kind for c in bundle.report.required_connections] == ["knowledge_base"]
    assert "retrieval_as_a_step" in warned(bundle) and len(compiled(bundle).steps) == 2
    assert "CANARY-dataset" not in bundle.model_dump_json()


def test_human_input_becomes_an_input_step():
    ask = dnode("h", "human-input", form_content="Approve the plan?", inputs=[{"output_variable_name": "note"}])
    step = only(compiled(run(line(start(), ask, end(("h", "note"))))), InputStep)
    assert step.prompt == "Approve the plan?" and "note" in step.resume_schema["properties"]


def test_a_plain_template_is_folded_and_jinja_logic_is_open():
    plain = dnode("t", "template-transform", template="Hello {{ name }}!",
                  variables=[{"variable": "name", "value_selector": ["s", "q"]}])
    bundle = run(line(start(), plain, llm(user="{{#t.output#}}"), end()))
    spec = compiled(bundle)
    assert len(spec.steps) == 2 and spec.steps[0].input["prompt"] == {"$template": "Hello {{ input.q }}!"}
    logic = run(line(start(), dnode("t", "template-transform", template="{% for x in y %}{{x}}{% endfor %}", variables=[]),
                     llm(), end()))
    assert codes(logic) == ["jinja_logic"]


@pytest.mark.parametrize("kind, data, code", [
    ("code", {"code": "def main(): pass"}, "code_node"),
    ("assigner", {}, "mutable_variables"),
    ("variable-aggregator", {}, "branch_value_merge"),
    ("document-extractor", {}, "binary_files"),
    ("tool", {"provider_type": "builtin", "provider_id": "acme/search", "tool_name": "search"}, "mcp_tool_as_a_step"),
    ("something-new", {}, "unmapped_node"),
])
def test_what_has_no_equivalent_is_an_open_item(kind, data, code):
    bundle = run(line(start(), dnode("x", kind, **data), llm(), end()))
    assert codes(bundle) == [code]
    assert [s.input["reason"] for s in compiled(bundle).steps if getattr(s, "tool_id", "") == TODO_TOOL_ID] == [code]


def test_triggers_are_suggested_and_notes_dropped():
    note = {"id": "n", "type": "custom-note", "data": {"text": "CANARY-note", "author": "CANARY-author"}}
    trigger = dnode("tr", "trigger-schedule", cron_expression="0 9 * * *")
    bundle = run(dify([trigger, llm(user="go"), end(), note], [("tr", "m"), ("m", "e")]))
    assert any("0 9 * * *" in s for s in bundle.suggested) and "CANARY" not in bundle.model_dump_json()


def test_a_one_model_chatflow_becomes_an_agent():
    answer = dnode("a", "answer", answer="{{#m.text#}}")
    bundle = run(line(start(), llm(user="{{#sys.query#}}"), answer, mode="advanced-chat"))
    assert bundle.workflows == () and len(bundle.agents) == 1 and bundle.report.outcome == "lossless"


def test_another_chatflow_becomes_a_one_turn_workflow_with_a_warning():
    answer = dnode("a", "answer", answer="Result: {{#n.text#}}")
    bundle = run(line(start(), llm(user="{{#sys.query#}}"), llm("n", user="{{#m.text#}}"), answer, mode="advanced-chat"))
    spec = compiled(bundle)
    assert "multi_turn_chat_app" in warned(bundle) and "query" in spec.input_schema["properties"]
    assert bundle.report.outcome == "partial"


@pytest.mark.parametrize("bad", [["a"], {"a": 1}, 7, None])
def test_an_edge_that_names_no_node_is_ignored(bad):
    bundle = run(dify([start(), llm(), end()], [("s", "m"), ("m", "e"), (bad, "m"), ("m", copy.deepcopy(bad))]))
    assert len(compiled(bundle).steps) == 2
