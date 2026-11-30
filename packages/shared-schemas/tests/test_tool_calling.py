"""Which models call tools: provider report, operator declaration, static families, and which specs need it."""

from __future__ import annotations

import pytest

from eap_schemas import AgentSpec
from eap_schemas.tool_calling import (
    cloudflare_function_calling,
    gateway_tool_calling,
    spec_tool_uses,
    tool_calling_support,
)

DECLARE = "EAP_TOOL_CALLING_MODELS"


def test_unknown_when_nothing_says():
    assert tool_calling_support("litellm", "CausalLM-34b-beta-4bit", env={}) is None


@pytest.mark.parametrize("reported", [True, False])
def test_the_provider_report_answers(reported):
    assert tool_calling_support("litellm", "m", reported, env={}) is reported


@pytest.mark.parametrize(
    "name", ["claude-3-5-sonnet-20241022", "claude-sonnet-4-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-2"]
)
def test_anthropic_families_call_tools(name):
    assert tool_calling_support("anthropic", name, env={}) is True


@pytest.mark.parametrize(
    ("provider", "name"), [("anthropic", "claude-2.1"), ("anthropic", "claude-instant-1"), ("litellm", "claude-sonnet-5-5")]
)
def test_the_static_table_claims_only_what_is_certain(provider, name):
    assert tool_calling_support(provider, name, env={}) is None


def test_a_provider_false_wins_over_the_static_table():
    assert tool_calling_support("anthropic", "claude-opus-5-5", False, env={}) is False


@pytest.mark.parametrize("declared", ["litellm:gemma4-mlx-bf16", "litellm:*", "openai:x, litellm:gemma4-mlx-bf16 "])
@pytest.mark.parametrize("reported", [None, False])
def test_the_operator_declaration_wins_over_everything(declared, reported):
    assert tool_calling_support("litellm", "gemma4-mlx-bf16", reported, env={DECLARE: declared}) is True


def test_a_declaration_names_only_what_it_names():
    env = {DECLARE: "litellm:other,openai:*"}
    assert tool_calling_support("litellm", "gemma4-mlx-bf16", env=env) is None
    assert tool_calling_support("litellm", "gemma4-mlx-bf16", False, env=env) is False


def test_the_scripted_test_models_are_the_platform_s_own():
    assert tool_calling_support("test", "ticket", env={}) is True


def test_gateway_report_reads_supports_function_calling_of_model_info():
    body = {"data": [
        {"model_name": "yes", "model_info": {"supports_function_calling": True}},
        {"model_name": "no", "model_info": {"supports_function_calling": False}},
        {"model_name": "null", "model_info": {"supports_function_calling": None}},
        {"model_name": "silent", "model_info": {"max_tokens": 1}},
        {"model_name": "mixed", "model_info": {"supports_function_calling": True}},
        {"model_name": "mixed", "model_info": {"supports_function_calling": False}},
        {"model_name": "partly", "model_info": {}},
        {"model_name": "partly", "model_info": {"supports_function_calling": True}},
        "junk",
    ]}
    assert gateway_tool_calling(body) == {"yes": True, "no": False, "mixed": False, "partly": True}


@pytest.mark.parametrize("body", [None, [], {"data": "x"}])
def test_gateway_report_of_an_unexpected_body_is_empty(body):
    assert gateway_tool_calling(body) == {}


@pytest.mark.parametrize(
    ("properties", "expected"),
    [
        ([{"property_id": "function_calling", "value": "true"}], True),
        ([{"property_id": "function_calling", "value": "false"}], False),
        ({"function_calling": True}, True),
        ([], None),
        (None, None),
    ],
)
def test_cloudflare_catalogue_row(properties, expected):
    assert cloudflare_function_calling({"name": "@cf/x", "properties": properties}) is expected


def _spec(**over) -> AgentSpec:
    return AgentSpec.model_validate({"name": "A", "model": {"provider": "test", "name": "echo"}, **over})


def test_a_plain_agent_uses_no_tool():
    assert spec_tool_uses(_spec()) == []
    assert spec_tool_uses(_spec(memory={})) == []  # history only: no tool
    assert spec_tool_uses(_spec(memory={"working": {"read_only": True}})) == []
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    assert spec_tool_uses(_spec(output={"json_schema": schema, "mode": "native"})) == []
    assert spec_tool_uses(_spec(output={"json_schema": schema, "mode": "prompted"})) == []


UUID = "0e6f6c1e-3b0a-4b8e-9a52-0d9f7f5b3c11"


@pytest.mark.parametrize(
    ("over", "use"),
    [
        ({"tools": ["tickets.create"]}, "built-in tools"),
        ({"tools": ["workflows.manage"]}, "built-in tools"),
        ({"mcp_tools": [{"server": "crm", "tool": "find"}]}, "MCP tools"),
        ({"agent_tools": [{"agent_id": UUID, "name": "helper"}]}, "agents as tools"),
        ({"workflow_tools": [{"workflow_id": UUID, "name": "flow"}]}, "workflows as tools"),
        ({"knowledge_bases": [{"id": UUID}]}, "knowledge search"),
        ({"memory": {"working": {}}}, "working memory"),
        ({"output": {"json_schema": {"type": "object", "properties": {"a": {"type": "string"}}}}}, "structured output"),
    ],
)
def test_every_kind_of_tool_counts(over, use):
    assert spec_tool_uses(_spec(**over)) == [use]
