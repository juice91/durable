"""The Architect's publish card warns when the model of an agent with tools cannot call them.

A stub replaces the providers' HTTP call (eap_worker.tool_calling_reports._get_json): no network.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_worker import tool_calling_reports
from eap_worker.architect_tools import (
    approval_summary_text,
    publish_agent_sync,
    restore_agent_version_sync,
    save_agent,
)
from eap_schemas.architect import AllowlistModel

from .test_architect_tools import APP_DB_URL, agent_spec, allowlist, run

GATEWAY = {"data": [
    {"model_name": "unable", "model_info": {"supports_function_calling": False}},
    {"model_name": "able", "model_info": {"supports_function_calling": True}},
]}


@pytest.fixture(scope="module")
def engine():
    eng = create_engine(APP_DB_URL)
    yield eng
    eng.dispose()


@pytest.fixture
def tenant(engine):
    tenant_id = f"t_{uuid.uuid4().hex[:10]}"
    yield tenant_id
    with engine.begin() as conn:
        for table in ("agent_versions", "agents"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant_id})


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*,litellm:*")
    for name in ("OPENAI_BASE_URL", "LITELLM_API_KEY", "CLOUDFLARE_API_TOKEN", "EAP_CLOUDFLARE_API_TOKEN",
                 "EAP_CLOUDFLARE_ACCOUNT_ID", "EAP_TOOL_CALLING_MODELS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EAP_LITELLM_BASE_URL", "https://gateway.example.test/v1")
    monkeypatch.setenv("EAP_LITELLM_API_KEY", "sk-fake")


@pytest.fixture
def calls(monkeypatch):
    seen: list[str] = []

    def get(url, headers):
        seen.append(url)
        assert headers["Authorization"] == "Bearer sk-fake"
        return GATEWAY

    monkeypatch.setattr(tool_calling_reports, "_get_json", get)
    return seen


def saved(engine, tenant, model: str, tools=("clock.now",)):
    models = allowlist(models=(AllowlistModel(id=model, provider=model.partition(":")[0]),), default_model=model)
    result = run(save_agent(engine, tenant, agent_spec(id="helper", model=model, tools=tools), allowlist=models))
    assert result["status"] == "draft", result


def test_publish_and_restore_warn_for_a_model_the_gateway_says_cannot(engine, tenant, calls):
    saved(engine, tenant, "litellm:unable")
    done = publish_agent_sync(engine, tenant, "helper")
    assert done["status"] == "published", done
    [warning] = done["warnings"]
    assert "'litellm:unable' does not call tools" in warning
    assert calls == ["https://gateway.example.test/model/info"]

    saved(engine, tenant, "litellm:able")
    assert publish_agent_sync(engine, tenant, "helper")["warnings"] == []
    restored = restore_agent_version_sync(engine, tenant, "helper", 1)
    assert "does not call tools" in restored["warnings"][0]


def test_declared_model_and_agent_without_tools_are_quiet(engine, tenant, calls, monkeypatch):
    saved(engine, tenant, "litellm:unable", tools=())
    assert publish_agent_sync(engine, tenant, "helper")["warnings"] == []
    monkeypatch.setenv("EAP_TOOL_CALLING_MODELS", "litellm:unable")
    saved(engine, tenant, "litellm:unable")
    assert publish_agent_sync(engine, tenant, "helper")["warnings"] == []


def test_an_unreachable_gateway_leaves_it_unknown_and_publishes(engine, tenant, monkeypatch):
    def down(url, headers):
        raise ConnectionError("gateway down")

    monkeypatch.setattr(tool_calling_reports, "_get_json", down)
    saved(engine, tenant, "litellm:unable")
    done = publish_agent_sync(engine, tenant, "helper")
    assert done["status"] == "published", done
    assert "it is not known whether model 'litellm:unable' calls tools" in done["warnings"][0]


def test_cloudflare_catalogue_pages_are_read(monkeypatch):
    monkeypatch.delenv("EAP_LITELLM_BASE_URL")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-fake")
    monkeypatch.setenv("EAP_CLOUDFLARE_ACCOUNT_ID", "acct")
    monkeypatch.setenv("EAP_CLOUDFLARE_GATEWAY_ID", "gw")
    pages: list[str] = []

    def get(url, headers):
        pages.append(url)
        assert headers == {"Authorization": "Bearer cf-fake", "cf-aig-gateway-id": "gw"}
        rows = [{"name": f"@cf/m/{len(pages)}-{i}", "properties": []} for i in range(100 if len(pages) == 1 else 1)]
        if len(pages) == 2:
            rows[0]["properties"] = [{"property_id": "function_calling", "value": "false"}]
        return {"result": rows}

    monkeypatch.setattr(tool_calling_reports, "_get_json", get)
    reported = tool_calling_reports.tool_calling_reports()
    assert reported("cloudflare", "@cf/m/2-0") is False and reported("cloudflare", "@cf/m/1-0") is None
    assert len(pages) == 2 and pages[1].endswith("page=2")


def test_nothing_configured_asks_nobody(monkeypatch):
    monkeypatch.delenv("EAP_LITELLM_BASE_URL")
    monkeypatch.setattr(tool_calling_reports, "_get_json", lambda *a: pytest.fail("no provider is configured"))
    assert tool_calling_reports.tool_calling_reports()("litellm", "x") is None


def test_the_approval_card_says_it_before_anyone_approves(engine, tenant, calls):
    saved(engine, tenant, "litellm:unable")
    card = approval_summary_text(engine, tenant, "architect.publish_agent", {"id": "helper"})
    assert "'litellm:unable' does not call tools" in card
    publish_agent_sync(engine, tenant, "helper")
    saved(engine, tenant, "litellm:able")
    publish_agent_sync(engine, tenant, "helper")
    restore = approval_summary_text(engine, tenant, "architect.restore_agent_version", {"id": "helper", "version": 1})
    assert "'litellm:unable' does not call tools" in restore
