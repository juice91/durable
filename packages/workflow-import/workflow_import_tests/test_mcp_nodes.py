"""MCP tool nodes that name their tool become `mcp_tool` steps whose server a person still chooses."""

import json

import pytest

from eap_schemas.workflows import TODO_TOOL_ID, McpToolStep, ToolStep, walk_steps
from workflow_import_tests.builders import AI, chain, codes, compiled, dify, dnode, n8n, node, run, start

LITERAL = "fake-literal-value-123"


def mcp_node(parameters=None, name="Tracker", kind="mcpClient", **extra):
    given = {"endpointUrl": "https://mcp.example.com/private-path", "tool": {"__rl": True, "value": "create_issue",
             "mode": "list"}, **(parameters or {})}
    return node(name, AI + kind, given, **extra)


def fetch():
    return node("Get", "httpRequest", {"url": "https://api.example.com/items", "method": "GET"})


def found(bundle) -> McpToolStep:
    (step,) = [s for _, s in walk_steps(compiled(bundle).steps) if isinstance(s, McpToolStep)]
    return step


def test_an_n8n_mcp_client_node_becomes_a_step_without_a_server():
    values = {"title": "={{ $json.name }}", "priority": 2, "apiKey": LITERAL}
    bundle = run(chain(start(), fetch(), mcp_node({"parameters": {"mappingMode": "defineBelow", "value": values}})))
    get, step = compiled(bundle).steps
    assert (step.tool, step.server, step.on_error) == ("create_issue", None, "fail")
    assert step.input["title"] == {"$ref": f"steps.{get.id}.output.json.name"} and step.input["priority"] == 2
    (secret,) = bundle.report.required_secrets
    assert step.input["apiKey"] == secret.reference and LITERAL not in bundle.model_dump_json()
    assert [(i.code, i.step_id) for i in bundle.report.open_items] == [("mcp_server_unbound", step.id)]
    (connection,) = bundle.report.required_connections
    assert (connection.kind, connection.service, connection.used_by) == ("mcp_server", "mcp.example.com", (step.id,))
    assert "private-path" not in bundle.model_dump_json(include={"workflows", "report"})


def test_json_arguments_and_continue_on_error_are_kept():
    bundle = run(chain(start(), fetch(), mcp_node(
        {"inputMode": "json", "jsonInput": '={"title": "{{ $json.name }}", "labels": ["a"]}'},
        onError="continueRegularOutput")))
    step = found(bundle)
    assert step.on_error == "continue" and step.input["labels"] == ["a"]
    assert "$template" in json.dumps(step.input["title"]) or "$ref" in json.dumps(step.input["title"])


def test_what_the_next_node_reads_is_the_steps_output():
    after = node("Post", "httpRequest", {"url": "=https://api.example.com/{{ $json.id }}", "method": "GET"})
    bundle = run(chain(start(), mcp_node(), after))
    first, second = compiled(bundle).steps
    assert second.input["url"] == {"$template": f"https://api.example.com/{{{{ steps.{first.id}.output.id }}}}"}


def test_a_file_of_only_an_mcp_node_is_not_rejected():
    bundle = run(chain(start(), mcp_node()))
    assert bundle.report.outcome == "partial"


@pytest.mark.parametrize("tool", ["={{ $json.tool }}", "", None, {"__rl": True, "value": ""}, "x" * 129])
def test_a_node_that_names_no_tool_stays_open(tool):
    bundle = run(chain(start(), mcp_node({"tool": tool})))
    assert codes(bundle) == ["mcp_tool_as_a_step"]
    assert [s.input["reason"] for s in compiled(bundle).steps if isinstance(s, ToolStep) and s.tool_id == TODO_TOOL_ID]
    assert [c.kind for c in bundle.report.required_connections] == ["mcp_server"]


def test_an_mcp_tool_offered_to_a_model_is_still_a_connection():
    model = node("Agent", AI + "agent", {"text": "hello"})
    offered = mcp_node(kind="mcpClientTool", name="Offered")
    bundle = run(n8n([start(), model, offered], [("Start", "Agent"), ("Offered", "ai_tool", 0, "Agent")]))
    assert not [s for _, s in walk_steps(compiled(bundle).steps) if isinstance(s, McpToolStep)]
    assert [(c.kind, c.service) for c in bundle.report.required_connections] == [("mcp_server", "mcpClientTool")]


def dify_tool(**data):
    given = {"provider_type": "mcp", "provider_id": "tracker", "tool_name": "create_issue", **data}
    nodes = [dnode("start", "start", variables=[{"variable": "name", "type": "text-input", "required": True}]),
             dnode("act", "tool", **given),
             dnode("end", "end", outputs=[{"variable": "made", "value_selector": ["act", "id"]}])]
    return dify(nodes, [("start", "act"), ("act", "end")])


def test_a_dify_mcp_tool_node_becomes_a_step_without_a_server():
    bundle = run(dify_tool(tool_parameters={
        "title": {"type": "mixed", "value": "Issue {{#start.name#}}"},
        "owner": {"type": "variable", "value": ["start", "name"]},
        "labels": {"type": "constant", "value": ["a"]},
        "unset": {"type": "constant", "value": None},
    }, tool_configurations={"token": {"type": "constant", "value": LITERAL}}, error_strategy="default-value"), "app.yml")
    step = found(bundle)
    assert (step.tool, step.server, step.on_error) == ("create_issue", None, "continue")
    assert step.input["title"] == {"$template": "Issue {{ input.name }}"}
    assert step.input["owner"] == {"$ref": "input.name"} and step.input["labels"] == ["a"] and "unset" not in step.input
    (secret,) = bundle.report.required_secrets
    assert step.input["token"] == secret.reference and LITERAL not in bundle.model_dump_json()
    assert codes(bundle) == ["mcp_server_unbound"]
    assert [(c.kind, c.service, c.used_by) for c in bundle.report.required_connections] == [
        ("mcp_server", "tracker", (step.id,))]
    returned = compiled(bundle).steps[-1]
    assert f"steps.{step.id}.output.id" in json.dumps(returned.input)


def test_a_dify_mcp_node_that_reads_what_cannot_be_mapped_stays_open():
    bundle = run(dify_tool(tool_parameters={"title": {"type": "variable", "value": ["env", "name"]}}), "app.yml")
    assert codes(bundle) == ["runtime_variable"]
