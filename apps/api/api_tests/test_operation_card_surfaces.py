"""The operation card on every surface a person or a client decides it on (design: "Studio operations as cards", 4.4 and
9.1): the inbox item, the MCP control tools and AG-UI. Each shows the card and its hash, `summary` is complete on its own
(a client that knows no cards still shows everything), and approving needs the hash on every surface (a client that never
rendered the card cannot approve it). Rule 1 of the approval rules is the same on all of them."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from pydantic import BaseModel, ConfigDict

from eap_run_store import ApiKeyStore, EventLog, OperationProposalStore
from eap_run_store.actor import RunActor
from eap_run_store.operations import NewProposal
from eap_schemas.operations import Card, CardTarget, RequestedBy, card_hash, plain_text

from eap_api.ag_ui.resume_entries import resume_decisions
from eap_api.ag_ui.input import ResumeEntry
from eap_api.ag_ui.translate import tool_interrupt
from eap_api.services.operations.registry import OPERATIONS, Facts, Outcome
from eap_api.services.publish_agents import content_hash

from .conftest import get_auth_header
from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import ALICE, cleanup, key_run  # noqa: F401 - fixtures
from .test_agui8_workflow_endpoints import (  # noqa: F401 - fixtures
    Script, ag, body, check, finished, post, publish, script, tenant,
)
from .test_operation_approval import (
    STATE, Granting, GrantingWithoutAnAnswer, Thing, decide, open_card, person, proposal, wait_for_approval,
)
from .test_operations_assess import bot, ok  # noqa: F401 - fixtures

pytestmark = requires_pg

SECRET = "sk-abcdefghijklmnopqrstuvwx"


class Light(Thing):
    id = "test.light"
    tier = 1


@pytest.fixture
def things(monkeypatch, world):  # noqa: F811
    STATE.clear()
    STATE.update(world=world, admins={"alice"}, version=1, executed=[], denied={"nobody"}, fail=None, delay=0.0,
                 wakes_at_execute=[])
    for entry in (Thing(), Granting(), GrantingWithoutAnAnswer(), Light()):
        monkeypatch.setitem(OPERATIONS._ops, entry.id, entry)
    yield
    for t in world.tenants:
        world.sql("DELETE FROM operation_proposals WHERE tenant_id = :t", t=t)


def inbox(bot, headers=None) -> dict[str, dict]:  # noqa: F811
    with bot.world.rest() as c:
        r = c.get("/approvals", headers=headers or bot.headers)
    assert r.status_code == 200, r.text
    return {i["approval_key"]: i for i in r.json()["items"]}


def one(bot, call: str, headers=None) -> dict:  # noqa: F811
    with bot.world.rest() as c:
        r = c.get(f"/approvals/{bot.run_id}/tool/{call}", headers=headers or bot.headers)
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------------------------------------------ the inbox


def test_inbox_item_has_card_hash_and_complete_summary(things, bot):  # noqa: F811
    call = uuid.uuid4().hex
    answer = ok(bot, "assess", {"operation": "test.thing", "args": {"thing_id": "t1"}, "why": "It is needed."}, call=call)
    wait_for_approval(bot, call, "Change 't1'")  # what the waiting event carries may be cut: the item does not depend on it
    stored = proposal(bot, call)
    for item in (inbox(bot)[call], one(bot, call)):
        assert item["card_hash"] == answer["card_hash"] == stored.card_hash
        assert item["summary"] == answer["summary"] == plain_text(Card.model_validate(stored.card))
        assert item["card"] == stored.card
        assert item["card"]["operation"] == "test.thing" and item["card"]["why"] == "It is needed."
        assert "The Bot says: It is needed." in item["summary"] and "Undo: cannot be undone" in item["summary"]
        assert card_hash(Card.model_validate(item["card"])) == item["card_hash"]
    # A card with no proposal reads as it always did.
    wait_for_approval(bot, "plain", "Send the mail")
    plain = inbox(bot)["plain"]
    assert plain["summary"] == "Send the mail" and "card" not in plain and "card_hash" not in plain
    assert "card" not in one(bot, "plain")


def test_a_decided_card_keeps_its_card_and_hash(things, bot):  # noqa: F811
    call, card_hash_ = open_card(bot)
    assert decide(bot, call, card_hash=card_hash_).status_code == 200
    with bot.world.rest() as c:
        r = c.get("/approvals", params={"status": "decided"}, headers=bot.headers)
    (item,) = [i for i in r.json()["items"] if i["approval_key"] == call]
    assert item["card_hash"] == card_hash_ and item["card"]["operation"] == "test.thing"


def test_grants_can_approve_is_per_viewer_and_does_not_change_card_hash(things, bot):  # noqa: F811
    call, shown_hash = open_card(bot, "test.granting")
    assert "can_approve" not in proposal(bot, call).card["grants"]  # the stored card holds no viewer fact
    admin = inbox(bot)[call]
    other = inbox(bot, person(bot, "bob"))[call]
    assert admin["card"]["grants"]["can_approve"] is True
    assert other["card"]["grants"]["can_approve"] is False
    for item in (admin, other):
        assert "Files" in item["card"]["grants"]["message"]
        assert item["card"]["grants"]["newly_uses"] == {"mcp_servers": ["Files"], "secrets": []}
        assert item["card_hash"] == shown_hash == card_hash(Card.model_validate(item["card"]))
    assert admin["summary"] == other["summary"]  # the words do not depend on who reads them
    # What the item says is what approving does.
    assert decide(bot, call, card_hash=shown_hash, headers=person(bot, "bob")).status_code == 403
    assert decide(bot, call, card_hash=shown_hash).status_code == 200


def test_a_card_that_grants_without_saying_who_may_approve_says_nobody_can(things, bot):  # noqa: F811
    call, _ = open_card(bot, "test.granting_silently")
    grants = inbox(bot)[call]["card"]["grants"]
    assert grants["can_approve"] is False and grants["message"]


def test_masked_callers_get_a_masked_card(things, bot):  # noqa: F811
    call = uuid.uuid4().hex
    answer = ok(bot, "assess", {"operation": "test.thing", "args": {"thing_id": "t1"}, "why": f"Use {SECRET} for it."},
                call=call)
    wait_for_approval(bot, call, answer["summary"])
    studio = inbox(bot)[call]
    assert SECRET in studio["card"]["why"] and SECRET in studio["summary"]  # Studio's card is as it was
    key = ApiKeyStore(bot.world.app.state.database_engine).create(
        bot.tenant, name="k", created_by="test", scopes=["mcp"]).key
    reply = bot.world.call(key, "approvals.list", {})
    assert not reply.is_error, reply.data
    (item,) = [i for i in reply.data["items"] if i["approval_key"] == call]
    assert SECRET not in json.dumps(reply.data)
    assert "[REDACTED]" in item["card"]["why"] and "[REDACTED]" in item["summary"]
    assert item["card"]["operation"] == "test.thing" and item["card_hash"] == answer["card_hash"]  # shape and hash stay


# ------------------------------------------------------------------------------------------------------ MCP control


def mcp_decide(bot, key: str, call: str, decision: str = "approve", run_id: str | None = None, **extra):  # noqa: F811
    return bot.world.call(key, "approvals.decide", {
        "run_id": run_id or bot.run_id, "kind": "tool", "key": call, "decision": decision, **extra})


def test_approvals_decide_takes_card_hash_and_refuses_without_it(things, bot):  # noqa: F811
    key, _, own_run = key_run(bot, "mcp", "manage", "approvals:own")
    call, shown_hash = open_card(bot, run_id=own_run)
    refused = mcp_decide(bot, key, call, run_id=own_run)
    assert refused.is_error and refused.error["code"] == "card_required", refused.data
    wrong = mcp_decide(bot, key, call, run_id=own_run, card_hash="0" * 64)
    assert wrong.is_error and wrong.error["code"] == "card_required", wrong.data
    assert STATE["executed"] == [] and proposal(bot, call, own_run).status == "open"
    done = mcp_decide(bot, key, call, run_id=own_run, card_hash=shown_hash)
    assert not done.is_error, done.data
    assert done.data["decision"] == "approved" and done.data["operation"]["status"] == "succeeded", done.data
    assert len(STATE["executed"]) == 1 and proposal(bot, call, own_run).status == "succeeded"
    # A denial needs no hash.
    other, _ = open_card(bot, args={"thing_id": "t2"}, run_id=own_run)
    denied = mcp_decide(bot, key, other, "deny", run_id=own_run)
    assert not denied.is_error and denied.data["decision"] == "denied", denied.data
    assert proposal(bot, other, own_run).status == "denied" and len(STATE["executed"]) == 1


def architect_run(bot) -> tuple[str, str]:  # noqa: F811
    """(an architect-scope key, a run it started): the scope is an OAuth grant, so the key is made in the store. `manage`
    is what lets the run propose at all (writing is the proposer's right, not the approver's)."""
    made = ApiKeyStore(bot.world.app.state.database_engine).create(
        bot.tenant, name="architect", created_by="test", scopes=["mcp", "manage", "architect"])
    return made.key, bot.new_run(RunActor(kind="api_key", subject=made.record.id, key_id=made.record.id))


def test_tier_1_and_2_can_be_approved_by_an_architect_scope_key_but_only_for_its_own_runs(things, bot):  # noqa: F811
    key, own_run = architect_run(bot)
    _, stranger_run = architect_run(bot)
    for operation in ("test.light", "test.thing"):  # tier 1 and tier 2
        call, shown_hash = open_card(bot, operation, run_id=own_run)
        done = mcp_decide(bot, key, call, run_id=own_run, card_hash=shown_hash)
        assert not done.is_error and done.data["operation"]["status"] == "succeeded", done.data
        assert proposal(bot, call, own_run).status == "succeeded"
    executed = len(STATE["executed"])
    assert executed == 2
    # Rule 1 is unchanged: a card of another key's run, or of a run no key started, needs a person.
    for run_id in (stranger_run, bot.run_id):
        call, shown_hash = open_card(bot, run_id=run_id)
        refused = mcp_decide(bot, key, call, run_id=run_id, card_hash=shown_hash)
        assert refused.is_error and refused.error["code"] == "approval_needs_person", refused.data
        assert proposal(bot, call, run_id).status == "open"
    assert len(STATE["executed"]) == executed
    # A key with the scope `manage` alone is no better on its own run.
    plain_key, _, plain_run = key_run(bot, "mcp", "manage")
    call, shown_hash = open_card(bot, run_id=plain_run)
    refused = mcp_decide(bot, plain_key, call, run_id=plain_run, card_hash=shown_hash)
    assert refused.is_error and refused.error["code"] == "approval_needs_person", refused.data
    assert len(STATE["executed"]) == executed


# ------------------------------------------------------------------------------------------------------ AG-UI


def test_the_interrupt_of_a_card_is_its_summary_and_carries_the_hash():
    summary = "Change 'w1'\nTarget: workflow 'w1'\nUndo: cannot be undone\nThe Bot says: Needed."
    data = {"tool_name": "operations__propose", "args": {"operation": "x"}, "summary": summary, "card_hash": "ab" * 32,
            "deadline": "2030-01-01T00:00:00+00:00"}
    interrupt = tool_interrupt("run-1", "call-1", data)
    assert interrupt.message == summary
    assert interrupt.metadata["pydanticos"] == {"run_id": "run-1", "tool_name": "operations__propose", "card_hash": "ab" * 32}
    # A call that has no card reads as it always did, a summary or not.
    for plain in ({"tool_name": "send_email", "args": {"to": "x"}}, {"tool_name": "send_email", "args": {}, "summary": "Mail it"}):
        interrupt = tool_interrupt("run-1", "call-1", plain)
        assert interrupt.message.startswith("Approve send_email(") and "card_hash" not in interrupt.metadata["pydanticos"]


class Widget:
    id = "test.widget"
    tier = 2
    summary = "Change a widget"
    inputs: tuple = ()
    self_only = False

    class args(BaseModel):  # noqa: N801
        model_config = ConfigDict(extra="forbid")

        thing_id: str

    executed: list = []

    def describe(self, ctx, args):  # pragma: no cover - the proposal is stored by the test
        raise AssertionError

    def subject(self, ctx, args):
        return {"thing_id": args.thing_id}

    def authorize(self, ctx, args):
        return None

    def execute(self, ctx, actor, args, inputs):
        self.executed.append((actor, args.thing_id))
        return Outcome("succeeded", None, "The widget was changed.", {"thing": args.thing_id})


@pytest.fixture
def operation_turns(monkeypatch, ag):  # noqa: F811
    """The turn plays what the worker does for an `operations__propose` call (Task 6.3): `assess` stored the proposal, and
    the waiting event carries its summary and hash."""
    widget = Widget()
    widget.executed = []
    monkeypatch.setitem(OPERATIONS._ops, widget.id, widget)
    shown: dict = {}

    def gated_turn(self, tenant, rid):
        log = self.log
        log.append(tenant, rid, "start", "run_started", {})
        call = {"tool_call_id": "call-1", "tool_name": "operations__propose",
                "args": {"operation": "test.widget", "args": {"thing_id": "w1"}, "why": "Needed."}}
        log.append(tenant, rid, "model:0:final", "model_message", {
            "model_request": 0, "text": "",
            "message": {"parts": [{"part_kind": "tool-call", "tool_call_id": "call-1", "tool_name": "operations__propose",
                                   "args": call["args"]}]},
        })
        now = datetime.now(timezone.utc)
        card = Card(
            operation="test.widget", title="Change widget 'w1'",
            target=CardTarget(kind="workflow", id="w1", name="w1", studio_url=None), effects=("it is changed",),
            undo="cannot be undone",
            requested_by=RequestedBy(agent_id=self.agent_id, agent_name="Helper", run_id=str(rid), subject="alice"),
            why="Needed.", tier=2, expires_at=now + timedelta(hours=1))
        hash_, summary = card_hash(card), plain_text(card)
        OperationProposalStore(self.app.state.database_engine).record(NewProposal(
            tenant_id=tenant, run_id=str(rid), tool_call_id="call-1", conversation_id=None, agent_id=self.agent_id,
            acts_for="alice", operation="test.widget", args={"thing_id": "w1"},
            args_hash=content_hash({"operation": "test.widget", "args": {"thing_id": "w1"}}),
            subject_hash=content_hash({"thing_id": "w1"}), card=card.model_dump(mode="json"), card_hash=hash_,
            summary=summary, tier=2, status="open", code=None, message=None, created_at=now, expires_at=card.expires_at))
        shown.update(card_hash=hash_, summary=summary, run_id=str(rid))
        log.append_approval_waiting(tenant, rid, "tool", "call-1", {
            **call, "summary": summary, "card_hash": hash_, "deadline": (now + timedelta(hours=1)).isoformat(),
            "workflow_id": str(rid), "batch": ["call-1"]})

    monkeypatch.setattr(Script, "_gated_turn", gated_turn)
    yield widget, shown
    with ag[1].state.database_engine.begin() as conn:
        for t in ag[1].state.test_tenants:
            conn.execute(text("DELETE FROM operation_proposals WHERE tenant_id = :t"), {"t": t})


def test_ag_ui_interrupt_shows_the_full_summary_and_card_hash(ag, tenant, script, operation_turns):  # noqa: F811
    client, app = ag
    _, shown = operation_turns
    h = get_auth_header(tenant, "alice")
    publish(client, h, script)
    url = f"/api/v1/ag-ui/agents/{script.agent_id}"
    status, _, frames = post(client, url, {**body("chat", "a1"), "messages": [{"id": "u1", "role": "user", "content": "go"}]}, h)
    assert status == 200
    (interrupt,) = finished(frames)["outcome"]["interrupts"]
    assert interrupt["message"] == shown["summary"] and "The Bot says: Needed." in interrupt["message"]
    assert interrupt["metadata"]["pydanticos"]["card_hash"] == shown["card_hash"]
    assert interrupt["toolCallId"] == "call-1"


def test_ag_ui_resume_carries_card_hash_and_refuses_without_it(ag, tenant, script, operation_turns):  # noqa: F811
    client, app = ag
    widget, shown = operation_turns
    h = get_auth_header(tenant, "alice")
    publish(client, h, script)
    url = f"/api/v1/ag-ui/agents/{script.agent_id}"
    status, _, first = post(client, url, {**body("chat", "a1"), "messages": [{"id": "u1", "role": "user", "content": "go"}]}, h)
    assert status == 200
    (interrupt,) = finished(first)["outcome"]["interrupts"]

    def resume(run: str, payload: dict):
        return post(client, url, body("chat", run, resume=[
            {"interruptId": interrupt["id"], "status": "resolved", "payload": payload}]), h)

    # The payload rule: `card_hash` is a string of at most 64 characters.
    for bad in (123, "x" * 65, ["a"]):
        status, detail, _ = resume("r0", {"approved": True, "card_hash": bad})
        assert status == 422 and detail["detail"][0]["type"] == "resume_payload_invalid", (bad, detail)
    # Without the hash, or with another, approving is refused as everywhere else; nothing is decided or run.
    for payload in ({"approved": True}, {"approved": True, "card_hash": "0" * 64}):
        status, detail, _ = resume("r1", payload)
        assert status == 409 and "card_required" in json.dumps(detail), (status, detail)
    assert widget.executed == [] and proposal_status(app, tenant) == "open"
    # With the hash the person was shown it is carried out, once, as the approver.
    status, _, frames = resume("r2", {"approved": True, "card_hash": shown["card_hash"]})
    assert status == 200
    check(frames, known_tool_calls=["call-1"])
    assert widget.executed == [("alice", "w1")] and proposal_status(app, tenant) == "succeeded"


def test_ag_ui_denial_needs_no_hash(ag, tenant, script, operation_turns):  # noqa: F811
    client, app = ag
    widget, _ = operation_turns
    h = get_auth_header(tenant, "alice")
    publish(client, h, script)
    url = f"/api/v1/ag-ui/agents/{script.agent_id}"
    status, _, first = post(client, url, {**body("chat", "a1"), "messages": [{"id": "u1", "role": "user", "content": "go"}]}, h)
    (interrupt,) = finished(first)["outcome"]["interrupts"]
    status, _, frames = post(client, url, body("chat", "r1", resume=[{"interruptId": interrupt["id"], "status": "cancelled"}]), h)
    assert status == 200
    assert widget.executed == [] and proposal_status(app, tenant) == "denied"


def test_resume_decisions_pass_the_hash_on():
    ref = "approval:" + str(uuid.uuid4()) + ":tool:call-1"
    (decision,) = resume_decisions([ResumeEntry(interrupt_id=ref, status="resolved",
                                                 payload={"approved": True, "card_hash": "ab" * 32})])
    assert decision.card_hash == "ab" * 32
    (without,) = resume_decisions([ResumeEntry(interrupt_id=ref, status="resolved", payload={"approved": True})])
    assert without.card_hash is None


def proposal_status(app, tenant: str) -> str:
    return OperationProposalStore(app.state.database_engine).get(
        tenant, _only_run(app, tenant), "call-1").status


def _only_run(app, tenant: str) -> str:
    with app.state.database_engine.connect() as conn:
        return conn.execute(text("SELECT run_id FROM operation_proposals WHERE tenant_id = :t"), {"t": tenant}).scalar_one()
