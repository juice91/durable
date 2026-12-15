"""The approval card of a chat product (docs/mcp-control.md, "Approval cards"): `approvals.show` returns only what the
card draws, and names the static page that draws it (MCP Apps). The page's own behaviour is tested in Studio's vitest
(apps/studio/src/test/approvalCardPage.test.ts). No worker: a waiting approval is written through the event log."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import eap_api.mcp_control
from eap_api.mcp_control.approval_card import card_item
from eap_api.services.approvals import TIER3_CALLS

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_mcp_approval_links import ODD_KEY, STUDIO, _agent_run, _wait, waiting  # noqa: F401 - fixture
from .test_mcp_control_architect_scope import cleanup_agents, listed, setup  # noqa: F401 - fixtures

PAGE = Path(eap_api.mcp_control.__file__).with_name("approval_card.html").read_text(encoding="utf-8")
URI = f"ui://approvals/card-{hashlib.sha256(PAGE.encode()).hexdigest()[:8]}.html"
FIELDS = {"run_id", "kind", "key", "text", "can_approve", "card_hash", "studio_url"}


@requires_pg
def test_it_shows_only_the_cards_of_that_run(world, waiting, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO)
    shown = world.call(waiting.key, "approvals.show", {"run_id": waiting.tool_run})
    assert not shown.is_error, shown.data
    (item,) = shown.data["items"]
    assert set(item) == FIELDS  # no `args`
    assert (item["run_id"], item["kind"], item["key"]) == (waiting.tool_run, "tool", ODD_KEY)
    assert item["text"] == "send_email" and item["can_approve"] is True and item["card_hash"] is None
    assert item["studio_url"].startswith(f"{STUDIO}/approvals?approval={waiting.tool_run}%3A")
    (step,) = world.call(waiting.key, "approvals.show", {"run_id": waiting.step_run}).data["items"]
    assert (step["kind"], step["key"], step["text"]) == ("step", "check_gate", "OK?")


@requires_pg
def test_a_run_of_another_tenant_is_not_found(world, waiting):  # noqa: F811
    _, elsewhere = world.tenant_of()
    stranger = world.make_key(elsewhere)
    for run_id in (waiting.tool_run, waiting.step_run):
        assert world.call(stranger, "approvals.show", {"run_id": run_id}).error["code"] == "not_found"


@requires_pg
def test_a_secret_in_a_card_is_masked(world, waiting):  # noqa: F811
    run_id = _agent_run(world.app, waiting.tenant, waiting.agent_id)
    run_store, event_log = world.app.state.run_stores
    assert run_store.mark_running(waiting.tenant, uuid.UUID(run_id))
    event_log.append_approval_waiting(waiting.tenant, uuid.UUID(run_id), "tool", "c1", {
        "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), "workflow_id": run_id,
        "tool_call_id": "c1", "tool_name": "send_email", "args": {},
        "summary": "Send with Bearer not-a-real-bearer-value"})
    (item,) = world.call(waiting.key, "approvals.show", {"run_id": run_id}).data["items"]
    assert "not-a-real-bearer-value" not in item["text"] and "[REDACTED]" in item["text"]


@requires_pg
def test_a_connected_chat_product_gets_the_tool_and_the_page(world, setup):  # noqa: F811
    async def go():
        async with world.session(setup.key) as client:
            tools = {t.name: t for t in await client.list_tools()}
            resources = {str(r.uri) for r in await client.list_resources()}
            return tools["approvals.show"], resources, await client.read_resource(URI)

    tool, resources, (page,) = asyncio.run(go())
    assert tool.meta["ui"]["resourceUri"] == URI and URI in resources
    assert page.mime_type == "text/html;profile=mcp-app" and page.text == PAGE


@requires_pg
def test_the_architect_does_not_get_it(world, setup):  # noqa: F811
    assert "human_only" in listed(world, setup.manage)["approvals.show"]


@requires_pg
def test_the_text_form_has_the_link(world, waiting, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO)

    async def go():
        async with world.session(waiting.key) as client:
            return await client.call_tool("approvals.show", {"run_id": waiting.step_run})

    text = asyncio.run(go()).content[0].text
    assert f"{STUDIO}/approvals?approval={waiting.step_run}%3Acheck_gate" in text


def _item(**fields):
    return {"run_id": "r1", "kind": "tool", "approval_key": "c1", "tool_name": "send_email", "prompt": None,
            "summary": None, **fields}


def test_card_item_text():
    assert card_item(_item(summary="Publish Poster", prompt="OK?"))["text"] == "Publish Poster"
    assert card_item(_item(prompt="OK?"))["text"] == "OK?"
    assert card_item(_item())["text"] == "send_email"
    grants = {"can_approve": True, "message": "This version newly uses tickets."}
    for held in ({"grants": grants}, {"card": {"grants": grants}}):
        assert card_item(_item(summary="Publish Poster", **held))["text"] == (
            "Publish Poster\nThis version newly uses tickets.")


@pytest.mark.parametrize("fields,expected", [
    ({}, True),
    ({"grants": {"can_approve": True, "message": "m"}}, True),
    ({"card": {"tier": 2, "inputs": [], "grants": {}}, "card_hash": "h1"}, True),
    ({"resume_schema": None}, True),
    ({"grants": {"can_approve": False, "message": "m"}}, False),
    ({"card": {"grants": {"can_approve": False, "message": "m"}}}, False),
    ({"card": {"tier": 3}}, False),
    ({"card": {"inputs": [{"name": "token"}]}}, False),
    ({"secret": {"name": "token", "replaces": False, "used_by": []}}, False),
    ({"asked_by": {"reason": "why"}}, False),
    ({"asked_by": None}, False),  # a question whose context cannot be read still needs a typed answer
    ({"resume_schema": {"type": "object"}}, False),
    *(({"tool_name": name}, False) for call in sorted(TIER3_CALLS) for name in (call, call.replace(".", "__"))),
])
def test_card_item_can_approve(fields, expected):
    item = card_item(_item(**fields))
    assert item["can_approve"] is expected
    assert set(item) == FIELDS and item["card_hash"] == fields.get("card_hash")
