"""A connected chat product gives the person the approval card's link (docs/mcp-control.md, "Approval cards").

Every approval the control endpoint returns carries `studio_url`; `agent.chat` also says when this connection cannot
approve the card; a refusal of `approvals.decide` that a person can settle in Studio names the link. Nothing changes who
may decide what: the REST answers are as they were. No worker: a waiting approval is written through the event log, as
the worker's steps do."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam import Grant, ResourceRef

from eap_api.deps import iam_of
from eap_api.mcp_control.helpers import pending_approval
from eap_api.mcp_control.instructions import ARCHITECT_INSTRUCTIONS, MAX_CHARS

from .iam_model_engine import ModelServer
from .mcp_control_helpers import AGENT_SPEC, secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_mcp_oauth_flow import api, connect, oauth_world  # noqa: F401 - fixture

pytestmark = requires_pg

STUDIO = "https://studio.example.test"
# A tool call id is the model provider's choice: it may hold anything a query string gives a meaning to.
ODD_KEY = "call:1/a b+c&d=e#f%g?h"


def _wait(app, tenant, run_id, kind, key, *, tool_name="send_email", args=None) -> None:
    """What the worker's step writes when a run stops for a decision."""
    run_store, event_log = app.state.run_stores
    assert run_store.mark_running(tenant, uuid.UUID(str(run_id)))
    deadline = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    data = {"deadline": deadline, "workflow_id": str(run_id)}
    if kind == "tool":
        data |= {"tool_call_id": key, "tool_name": tool_name, "args": args if args is not None else {"to": "x"}}
    else:
        data |= {"step_id": key, "prompt": "OK?", "timeout_hours": 1}
    event_log.append_approval_waiting(tenant, uuid.UUID(str(run_id)), kind, key, data)


def _agent_run(app, tenant, agent_id) -> str:
    run_id = uuid.uuid4()
    app.state.run_stores[0].create_run(tenant, uuid.UUID(agent_id), 1, "hi", run_id)
    return str(run_id)


@pytest.fixture
def waiting(world):  # noqa: F811
    """A tenant with one waiting tool card (an odd key) and one waiting step card."""
    tenant, headers = world.tenant_of()
    agent_id = world.publish_agent(headers)
    tool_run = _agent_run(world.app, tenant, agent_id)
    _wait(world.app, tenant, tool_run, "tool", ODD_KEY)
    workflow_id = world.publish_workflow(headers, agent_id)
    step_run = str(uuid.uuid4())
    with world.rest() as c:
        r = c.post(f"/workflows/{workflow_id}/runs", json={"input": {"q": "x"}, "run_id": step_run}, headers=headers)
        assert r.status_code == 202, r.text
    _wait(world.app, tenant, step_run, "step", "check_gate")
    yield SimpleNamespace(
        tenant=tenant, headers=headers, agent_id=agent_id, tool_run=tool_run, step_run=step_run,
        key=world.make_key(headers, scopes=["mcp", "manage", "approvals:own"]))
    world.sql("DELETE FROM pending_approvals WHERE tenant_id = :t", t=tenant)


@pytest.mark.parametrize("studio", [STUDIO + "/", None])
def test_every_listed_approval_carries_the_link_that_resolves_back_to_it(world, waiting, monkeypatch, studio):  # noqa: F811
    if studio:
        monkeypatch.setenv("EAP_STUDIO_URL", studio)
    else:
        monkeypatch.delenv("EAP_STUDIO_URL", raising=False)
    listed = world.call(waiting.key, "approvals.list")
    assert not listed.is_error, listed.data
    items = {i["kind"]: i for i in listed.data["items"]}
    assert set(items) == {"tool", "step"}
    base = STUDIO if studio else ""
    assert items["step"]["studio_url"] == f"{base}/approvals?approval={waiting.step_run}%3Acheck_gate"
    assert items["tool"]["studio_url"].startswith(f"{base}/approvals?approval={waiting.tool_run}%3Acall%3A1%2F")
    assert " " not in items["tool"]["studio_url"] and "#" not in items["tool"]["studio_url"]
    for kind, run_id, key in (("tool", waiting.tool_run, ODD_KEY), ("step", waiting.step_run, "check_gate")):
        resolved = world.call(waiting.key, "link.resolve", {"url": items[kind]["studio_url"]})
        assert not resolved.is_error, resolved.data
        assert (resolved.data["kind"], resolved.data["id"], resolved.data["approval_key"]) == ("approval", run_id, key)
        assert resolved.data["studio_url"] == items[kind]["studio_url"]


def test_another_tenant_gets_no_approval_and_no_link(world, waiting, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO)
    _, elsewhere = world.tenant_of()
    stranger = world.make_key(elsewhere, scopes=["mcp", "manage", "approvals:own"])
    assert world.call(stranger, "approvals.list").data["items"] == []
    for kind, run_id, key in (("tool", waiting.tool_run, ODD_KEY), ("step", waiting.step_run, "check_gate")):
        refused = world.call(stranger, "approvals.decide", {
            "run_id": run_id, "kind": kind, "key": key, "decision": "approve"})
        assert refused.error["code"] == "not_found"
        assert STUDIO not in refused.error["message"] and "/approvals" not in refused.error["message"]


@pytest.mark.parametrize("kind", ["tool", "step"])
def test_approval_needs_person_names_the_link_and_rest_says_what_it_did(world, waiting, monkeypatch, kind):  # noqa: F811
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO)
    run_id, key = (waiting.tool_run, ODD_KEY) if kind == "tool" else (waiting.step_run, "check_gate")
    link = {i["kind"]: i for i in world.call(waiting.key, "approvals.list").data["items"]}[kind]["studio_url"]
    # A key without approvals:own decides nothing, and this one did not start the run.
    bare = world.make_key(waiting.headers, scopes=["mcp", "manage"])
    refused = world.call(bare, "approvals.decide", {"run_id": run_id, "kind": kind, "key": key, "decision": "approve"})
    assert refused.error["code"] == "approval_needs_person", refused.data
    assert refused.error["message"].startswith("A person decides approvals.")
    assert refused.error["message"].endswith(f"Open it in Studio: {link}")
    # An approval that does not exist is refused the same way, without a link to nothing.
    missing = world.call(bare, "approvals.decide", {"run_id": run_id, "kind": kind, "key": "nothing", "decision": "approve"})
    assert missing.error["code"] == "approval_needs_person" and STUDIO not in missing.error["message"], missing.data
    assert len(world.call(waiting.key, "approvals.list").data["items"]) == 2  # nothing was decided


def test_the_link_survives_a_long_refusal(world, waiting, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO + "/" + "p" * 500)  # longer than the error message's cap leaves room for
    bare = world.make_key(waiting.headers, scopes=["mcp", "manage"])
    refused = world.call(bare, "approvals.decide", {
        "run_id": waiting.step_run, "kind": "step", "key": "check_gate", "decision": "approve"})
    assert refused.error["message"].endswith(f"/approvals?approval={waiting.step_run}%3Acheck_gate"), refused.data


@pytest.fixture
def granting(oauth_world):  # noqa: F811
    """The OAuth world under a policy engine that keeps grants (the real OpenFGA model): `ada` an admin, `bo` an editor,
    the Architect, and an agent whose draft newly uses an MCP server."""
    w = oauth_world
    server = ModelServer()
    engine = server.policy()
    engine.roles = {"zitadel:ada": frozenset({"admin"}), "zitadel:bo": frozenset({"editor"})}
    w.world.app.state.iam = dataclasses.replace(iam_of(w.world.app), policy=engine)
    w.server = server
    # The Architect was published before the swap: give it its tenant link, and let `bo` decide its cards.
    architect = ResourceRef("agent", w.architect_id, w.tenant)
    asyncio.run(engine.register_resource(architect, None))
    asyncio.run(engine.grant(Grant("zitadel:bo", "approver", architect)))
    with w.world.rest() as c:
        r = c.post("/mcp-servers", json={"name": "tickets", "url": "https://example.com/mcp"}, headers=w.person)
        assert r.status_code in (200, 201), r.text
        r = c.post("/agents", json={"spec": {**AGENT_SPEC, "name": "Poster", "mcp_tools": [{"server": "tickets", "tool": "list"}]}},
                   headers=w.person)
        assert r.status_code == 201, r.text
        w.poster = r.json()["id"]
    yield w
    with w.world.app.state.database_engine.begin() as conn:
        delete_tenant_rows(conn, w.tenant, "mcp_server_secrets", "mcp_servers")


def _publish_card(w, run_id, call_id="call_publish") -> None:
    _wait(w.world.app, w.tenant, run_id, "tool", call_id, tool_name="architect__publish_agent", args={"id": w.poster})


def _chat_that_asks_to_publish(w, monkeypatch, key) -> dict:
    """`agent.chat` whose turn stops at the publish card (the worker's part is played at the enqueue)."""
    enqueue = w.world.fake.enqueue

    def enqueue_then_wait(options, *args):
        enqueue(options, *args)
        _publish_card(w, options["workflow_id"])

    monkeypatch.setattr(w.world.fake, "enqueue", enqueue_then_wait)
    turn = w.world.call(key, "agent.chat", {"agent_id": w.architect_id, "message": "publish Poster", "wait_seconds": 10})
    assert not turn.is_error, turn.data
    return turn.data


def test_a_connected_chat_product_is_told_before_it_tries_and_the_refusal_names_the_link(granting, monkeypatch):
    w = granting
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO)
    issued, _ = connect(w)  # ada, an admin, connects the chat product
    access = issued["access_token"]

    turn = _chat_that_asks_to_publish(w, monkeypatch, access)
    (pending,) = turn["pending_approvals"]
    link = f"{STUDIO}/approvals?approval={turn['run_id']}%3Acall_publish"
    assert pending["studio_url"] == link
    assert pending["grants"]["newly_uses"] == {"mcp_servers": ["tickets"], "secrets": []}
    assert pending["grants"]["can_approve"] is False  # an admin's connection is not the admin
    assert set(pending["grants"]) == {"newly_uses", "can_approve", "message"} and "tickets" in pending["grants"]["message"]
    (item,) = w.world.call(access, "approvals.list").data["items"]
    assert item["studio_url"] == link and item["grants"]["can_approve"] is False

    refused = w.world.call(access, "approvals.decide", {
        "run_id": turn["run_id"], "kind": "tool", "key": "call_publish", "decision": "approve"})
    assert refused.error["code"] == "grant_approval_required", refused.data
    assert "an admin must approve it. Open it in Studio: " + link in refused.error["message"]
    assert [i["status"] for i in w.world.call(access, "approvals.list").data["items"]] == ["pending"]
    assert not [t for t in w.server.tuples if t[1] == "granted_to"]

    # Over REST (Studio itself) the answers are as before: no link added, and the admin may approve.
    rest = api(w, "POST", f"/api/v1/runs/{turn['run_id']}/tool-approvals/call_publish/approve", json={}, headers=w.other)
    assert rest.status_code == 403 and rest.json()["code"] == "grant_approval_required", rest.text
    assert "Studio" not in rest.text and "studio_url" not in rest.text
    (seen,) = api(w, "GET", "/api/v1/approvals", headers=w.person).json()["items"]
    assert "studio_url" not in seen and seen["grants"]["can_approve"] is True


def test_a_card_of_a_run_the_connection_did_not_start_is_a_persons_with_the_link(granting, monkeypatch):
    w = granting
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO)
    issued, _ = connect(w)
    run_id = _agent_run(w.world.app, w.tenant, w.architect_id)
    _publish_card(w, run_id)
    refused = w.world.call(issued["access_token"], "approvals.decide", {
        "run_id": run_id, "kind": "tool", "key": "call_publish", "decision": "approve"})
    assert refused.error["code"] == "approval_needs_person", refused.data
    assert refused.error["message"].endswith(f"Open it in Studio: {STUDIO}/approvals?approval={run_id}%3Acall_publish")
    assert [i["status"] for i in w.world.call(issued["access_token"], "approvals.list").data["items"]] == ["pending"]


def test_a_key_without_the_cards_right_is_given_the_link(granting, monkeypatch):
    w = granting
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO)
    with w.world.rest() as c:
        made = c.post("/api-keys", json={"name": "k", "scopes": ["mcp", "manage", "approvals:own"]}, headers=w.person)
    assert made.status_code == 201, made.text
    key = made.json()["key"]  # no `publish` scope: it may not publish what the card publishes
    turn = _chat_that_asks_to_publish(w, monkeypatch, key)
    refused = w.world.call(key, "approvals.decide", {
        "run_id": turn["run_id"], "kind": "tool", "key": "call_publish", "decision": "approve"})
    assert refused.error["code"] == "forbidden", refused.data
    assert refused.error["message"].endswith(
        f"Open it in Studio: {STUDIO}/approvals?approval={turn['run_id']}%3Acall_publish")


def test_an_operation_cards_grant_line_is_in_the_pending_approval_too():
    fields = ("kind", "approval_key", "tool_name", "prompt", "args", "deadline", "on_timeout", "timeout_next",
              "deadline_reason", "reminded_at")
    grants = {"newly_uses": {"mcp_servers": ["tickets"], "secrets": []}, "can_approve": False, "message": "m"}
    item = dict.fromkeys(fields, None) | {"approval_key": "c", "card": {"title": "t", "grants": {**grants, "dynamic": False}}}
    assert pending_approval(item, "r")["grants"] == grants
    assert "grants" not in pending_approval(item | {"card": {"title": "t"}}, "r")


def test_the_role_statement_says_to_give_the_cards_link():
    for said in ("studio_url", "link", "can_approve", "approve it in Studio", "once they say it is done",
                 "Never ask them to find", "approvals.show"):
        assert said in ARCHITECT_INSTRUCTIONS, said
    assert len(ARCHITECT_INSTRUCTIONS) <= MAX_CHARS == 1200
