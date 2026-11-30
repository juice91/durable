"""Which models call tools: GET /models says so, and publishing an agent with tools warns when its model cannot.

A stub replaces the providers' HTTP call; the LiteLLM body is the shape its `GET /model/info` answers with.
"""

from __future__ import annotations

import pytest

from api_tests.conftest import get_auth_header
from eap_api import model_discovery

from .mcp_control_helpers import world  # noqa: F401 - fixture
from .test_mcp_control_manage import manage_key
from .test_model_discovery import DEEPSEEK, Stub, cf_page, get_models, install, models_body

CANNOT = "model_cannot_call_tools"
UNKNOWN = "model_tool_calling_unknown"


def row(name: str, **info):
    return {"model_name": name, "litellm_params": {"model": f"openai/{name}"},
            "model_info": {"id": f"id-{name}", "mode": "chat", "supports_vision": None, **info}}


INFO = {"data": [
    row("able", supports_function_calling=True),
    row("unable", supports_function_calling=False),
    row("silent", supports_function_calling=None),
]}


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setenv("EAP_LITELLM_BASE_URL", "https://gateway.example.test/v1")
    monkeypatch.setenv("EAP_LITELLM_API_KEY", "sk-fake")
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:ticket,litellm:*")
    monkeypatch.delenv("EAP_TOOL_CALLING_MODELS", raising=False)
    return install(monkeypatch, Stub({"/model/info": INFO, "/models": models_body("able", "absent", "silent", "unable")}))


def support(client, tenant) -> dict[str, bool | None]:
    return {i["id"]: i["function_calling"] for i in get_models(client, tenant)}


# ------------------------------------------------------------------------------------ GET /models


def test_models_report_what_the_gateway_says(client, tenant, gateway):
    assert support(client, tenant) == {
        "test:ticket": True, "litellm:able": True, "litellm:absent": None, "litellm:silent": None,
        "litellm:unable": False,
    }
    assert len(gateway.info_calls) == 1  # one lookup serves every model


def test_the_declaration_wins_in_the_model_list(client, tenant, gateway, monkeypatch):
    monkeypatch.setenv("EAP_TOOL_CALLING_MODELS", "litellm:unable,litellm:absent")
    found = support(client, tenant)
    assert found["litellm:unable"] is True and found["litellm:absent"] is True and found["litellm:silent"] is None


def test_explicit_wildcard_and_static_entries(client, tenant, monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "anthropic:claude-opus-5-5,openai:*,mistral:x")
    monkeypatch.delenv("EAP_TOOL_CALLING_MODELS", raising=False)
    found = support(client, tenant)
    assert found["anthropic:claude-opus-5-5"] is True and found["openai:*"] is None and found["mistral:x"] is None
    monkeypatch.setenv("EAP_TOOL_CALLING_MODELS", "openai:*")
    assert support(client, tenant)["openai:*"] is True


def test_models_report_what_cloudflare_says(client, tenant, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-fake")
    monkeypatch.setenv("EAP_CLOUDFLARE_ACCOUNT_ID", "acct")
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "cloudflare:*")
    props = {name: [{"property_id": "function_calling", "value": value}]
             for name, value in (("@cf/m/no", "false"), ("@cf/m/yes", "true"))}
    install(monkeypatch, Stub({"/ai/models/search": cf_page(["@cf/m/no", "@cf/m/yes", "@cf/m/x", DEEPSEEK], props=props)}))
    found = support(client, tenant)
    assert found == {"cloudflare:@cf/m/no": False, "cloudflare:@cf/m/yes": True, "cloudflare:@cf/m/x": None,
                     f"cloudflare:{DEEPSEEK}": True}


def test_a_failed_model_info_leaves_support_unknown(client, tenant, gateway, monkeypatch):
    install(monkeypatch, Stub({"/models": models_body("able")}, failures={"/model/info": ConnectionError("down")}))
    assert support(client, tenant)["litellm:able"] is None


# ------------------------------------------------------------------------------------ publish


def _h(tenant):
    return get_auth_header(tenant, "alice")


def spec(model: str, **over):
    provider, _, name = model.partition(":")
    return {"name": "Tooled", "model": {"provider": provider, "name": name}, "tools": ["tickets.create"], **over}


def create(client, tenant, body) -> str:
    r = client.post("/api/v1/agents", json={"spec": body}, headers=_h(tenant))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def publish(client, tenant, agent_id):
    r = client.post(f"/api/v1/agents/{agent_id}/versions", headers=_h(tenant))
    assert r.status_code == 201, r.text
    return r.json()["warnings"]


def codes(warnings):
    return [(w["code"], w["path"]) for w in warnings if w["code"] in (CANNOT, UNKNOWN)]


def publish_spec(client, tenant, body):
    return publish(client, tenant, create(client, tenant, body))


def test_publish_warns_when_the_model_cannot_call_tools(client, tenant, gateway):
    warnings = publish_spec(client, tenant, spec("litellm:unable"))
    assert codes(warnings) == [(CANNOT, "model")]
    [warning] = [w for w in warnings if w["code"] == CANNOT]
    assert "litellm:unable" in warning["message"] and "built-in tools" in warning["message"]


@pytest.mark.parametrize("model", ["litellm:silent", "litellm:absent"])
def test_publish_warns_when_support_is_unknown(client, tenant, gateway, model):
    warnings = publish_spec(client, tenant, spec(model))
    assert codes(warnings) == [(UNKNOWN, "model")]
    assert "EAP_TOOL_CALLING_MODELS" in warnings[-1]["message"]


@pytest.mark.parametrize("model", ["litellm:able", "test:ticket"])
def test_publish_is_quiet_for_a_model_that_calls_tools(client, tenant, gateway, model):
    assert codes(publish_spec(client, tenant, spec(model))) == []


@pytest.mark.parametrize("declared", ["litellm:silent", "litellm:*"])
def test_declaring_the_model_clears_the_warning(client, tenant, gateway, monkeypatch, declared):
    monkeypatch.setenv("EAP_TOOL_CALLING_MODELS", declared)
    assert codes(publish_spec(client, tenant, spec("litellm:silent"))) == []


@pytest.mark.parametrize("model", ["litellm:unable", "litellm:silent"])
def test_an_agent_without_tools_gets_no_warning(client, tenant, gateway, model):
    assert codes(publish_spec(client, tenant, spec(model, tools=[]))) == []


def test_a_bot_with_workflow_management_is_warned(client, tenant, gateway, monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_TOOLS", "workflows.manage")
    warnings = publish_spec(client, tenant, spec("litellm:unable", tools=["workflows.manage"], bot={}))
    assert codes(warnings) == [(CANNOT, "model")]


def test_every_model_of_the_chain_is_checked(client, tenant, gateway):
    fallbacks = [{"provider": "litellm", "name": "able"}, {"provider": "litellm", "name": "unable"}]
    warnings = publish_spec(client, tenant, spec("litellm:able", fallback_models=fallbacks[1:]))
    assert codes(warnings) == [(CANNOT, "fallback_models[0]")]


def test_restore_warns_too(client, tenant, gateway):
    agent_id = create(client, tenant, spec("litellm:unable"))
    publish(client, tenant, agent_id)
    r = client.patch(f"/api/v1/agents/{agent_id}", json={"spec": spec("litellm:able")}, headers=_h(tenant))
    assert r.status_code == 200, r.text
    assert codes(publish(client, tenant, agent_id)) == []
    r = client.post(f"/api/v1/agents/{agent_id}/versions/1/restore", headers=_h(tenant))
    assert r.status_code == 201, r.text
    assert codes(r.json()["warnings"]) == [(CANNOT, "model")]


def test_architect_page_publish_warns(client, tenant, gateway):
    body = {"name": "Greeter", "id": "greeter", "instructions": "Greet.", "model": "litellm:unable", "tools": ["clock.now"]}
    r = client.post("/api/v1/architect/agents", json={"spec": body, "publish": True}, headers=_h(tenant))
    assert r.status_code == 200, r.text
    assert codes(r.json()["warnings"]) == [(CANNOT, "model")]


def test_mcp_agent_publish_warns(world, monkeypatch):
    monkeypatch.delenv("EAP_TOOL_CALLING_MODELS", raising=False)
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*,mistral:*")
    _, h = world.tenant_of()
    key = manage_key(world, h)
    saved = world.call(key, "agent.save_draft", {"spec": spec("mistral:small")})
    assert not saved.is_error, saved.data
    published = world.call(key, "agent.publish", {"agent_id": saved.data["id"]})
    assert codes(published.data["warnings"]) == [(UNKNOWN, "model")]
