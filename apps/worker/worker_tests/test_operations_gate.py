"""`operations__propose` in a durable run (design: "Studio operations as cards", 4.2): the worker asks the API to write the
card (a recorded step), opens the approval only when the answer is a card, and puts the card's summary and hash in the
waiting event. The run is the in-process DBOS worker against the real API (a uvicorn thread) and real Postgres; the
operation is a private entry (`test.touch`) registered for the test."""

from __future__ import annotations

import json
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai.messages import ToolCallPart

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "api"))

from api_tests.conftest import dev_auth_mode  # noqa: E402,F401 - autouse fixture
from api_tests.mcp_control_helpers import secrets_key, world  # noqa: E402,F401 - fixtures
from api_tests.operation_probes import allow  # noqa: E402
from api_tests.test_operations_assess import Touch, TouchThree  # noqa: E402

from eap_api.services.operations.registry import OPERATIONS  # noqa: E402
from eap_run_store import ApprovalStore, OperationProposalStore  # noqa: E402
from eap_run_store.actor import RunActor  # noqa: E402
from eap_schemas.approvals import EVAL_DENIED_MESSAGE  # noqa: E402
from eap_worker import capabilities  # noqa: E402
from eap_worker.capabilities import SpecCapability  # noqa: E402
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, wait_terminal  # noqa: E402
from worker_tests.test_tool_approval import decide, wait_waiting  # noqa: E402

ALICE = RunActor(kind="user", subject="alice", on_behalf_of="alice", roles=("admin",))


def bot_spec(**extra: Any) -> dict[str, Any]:
    return {"name": "Bot", "instructions": "Propose.", "model": {"provider": "test", "name": "approval"},
            "tools": ["operations.propose"], **extra}


@pytest.fixture
def seam(world, secrets_key, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_API_INTERNAL_URL", world.base)
    monkeypatch.setenv("EAP_APPROVAL_POLL_SECONDS", "0.3")
    monkeypatch.setitem(OPERATIONS._ops, "test.touch", Touch())
    monkeypatch.setitem(OPERATIONS._ops, "test.touch3", TouchThree())
    tenant, headers = world.tenant_of()
    spec = bot_spec()
    agent_id = world.publish_agent(headers, spec)
    yield SimpleNamespace(world=world, tenant=tenant, headers=headers, agent_id=agent_id, spec=spec)
    for table in ("operation_proposals", "audit_log", "side_effects", "pending_approvals"):
        world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=tenant)


def proposing(seam, worker, client, operation: str = "test.touch", args: dict[str, Any] | None = None,
              why: str = "It is needed.", spec: dict[str, Any] | None = None, agent_id: str | None = None) -> uuid.UUID:
    """What the API does for a person's turn (the run row naming them, the hand-off), with a model that proposes."""
    run_id = uuid.uuid4()
    prompt = json.dumps({"tool": "operations__propose", "args": {
        "operation": operation, "args": args if args is not None else {"thing_id": "thing-1"}, "why": why}})
    agent = uuid.UUID(agent_id or seam.agent_id)
    worker.run_store.create_run(seam.tenant, agent, 1, prompt, run_id, actor=ALICE)
    return enqueue_run(client, worker.run_store, tenant_id=seam.tenant, spec=spec or seam.spec, input_text=prompt,
                       app_version=APP_VERSION, run_id=run_id, agent_id=agent, create_row=False)


def stored(seam, worker, run_id: uuid.UUID, call_id: str):
    return OperationProposalStore(worker.engine).get(seam.tenant, str(run_id), call_id)


def asked(worker, run_id: uuid.UUID) -> list[dict[str, Any]]:
    return [d for _s, _k, type_, d in event_rows(worker.engine, run_id) if type_ == "tool_approval_waiting"]


def approve(seam, client, run_id: uuid.UUID, card: dict[str, Any]) -> dict[str, Any]:
    """What a person's client does: the REST route with the card's hash (the change is made in this request), then the
    wake-up the API sends the worker (the poll would find the decision too)."""
    from eap_run_store.approvals import tool_approval_topic

    call = card["tool_call_id"]
    with seam.world.rest() as c:
        r = c.post(f"/runs/{run_id}/tool-approvals/{call}/approve", json={"card_hash": card["card_hash"]},
                   headers=seam.headers)
    assert r.status_code == 200, r.text
    client.send(str(run_id), {"tool_call_id": call, "decision": "approved"}, tool_approval_topic(str(run_id)))
    return r.json()


def finish(seam, worker, run_id: uuid.UUID) -> dict[str, Any]:
    run = wait_terminal(worker.run_store, seam.tenant, run_id)
    assert run["status"] == "completed", run["error"]
    return run


def test_a_card_answer_opens_the_approval_with_the_summary_and_the_hash(seam, worker, client):
    run_id = proposing(seam, worker, client)
    (card,) = wait_waiting(worker, run_id)
    proposal = stored(seam, worker, run_id, card["tool_call_id"])
    assert card["tool_name"] == "operations__propose"
    assert proposal.status == "open" and "Touch 'thing-1'" in card["summary"]
    assert card["summary"] == proposal.summary and card["card_hash"] == proposal.card_hash
    assert [(a["kind"], a["approval_key"]) for a in ApprovalStore(worker.engine).list_for_run(
        seam.tenant, str(run_id))] == [("tool", card["tool_call_id"])]
    decide(worker, client, seam.tenant, run_id, card["tool_call_id"], approve=False)
    assert "outcome=denied" in finish(seam, worker, run_id)["output"]


def test_a_refusal_opens_no_approval_and_the_model_reads_it(seam, worker, client):
    run_id = proposing(seam, worker, client, args={"thing_id": "refused-1"})
    run = finish(seam, worker, run_id)
    assert asked(worker, run_id) == []
    assert ApprovalStore(worker.engine).list_for_run(seam.tenant, str(run_id)) == []
    assert '"refused"' in run["output"] and "already touched" in run["output"], run["output"]
    assert seam.world.sql(
        "SELECT count(*) FROM operation_proposals WHERE tenant_id = :t AND status = 'open'", t=seam.tenant)[0][0] == 0


def test_an_error_answer_of_assess_reaches_the_model_with_its_own_code(seam, worker, client, monkeypatch):
    """`/assess` answered an HTTP error (so no proposal row exists): the model reads that code and message, not the
    `not_found` that `/result` has for a call with no row."""
    from eap_worker import operations_tools

    real = operations_tools.call_operations

    async def answering(tenant_id, run_id, path, args, tool_call_id=None):
        if path == "assess":
            return {"error": {"code": "run_not_allowed", "message": "this run may not propose"}}
        if path == "result":
            return {"status": "refused", "code": "not_found", "message": "There is no such proposal."}
        return await real(tenant_id, run_id, path, args, tool_call_id)

    monkeypatch.setattr(operations_tools, "call_operations", answering)
    run_id = proposing(seam, worker, client)
    run = finish(seam, worker, run_id)
    assert asked(worker, run_id) == []
    assert "run_not_allowed" in run["output"] and "this run may not propose" in run["output"], run["output"]
    assert "not_found" not in run["output"]


def test_every_proposal_waits_whatever_the_specs_approvals_say(seam, worker, client):
    spec = bot_spec(tools=["operations.propose", "clock.now"], approvals={"tools": ["clock.now"], "timeout_hours": 1})
    run_id = proposing(seam, worker, client, spec=spec, agent_id=seam.world.publish_agent(seam.headers, spec))
    (card,) = wait_waiting(worker, run_id)
    assert card["tool_name"] == "operations__propose" and card["card_hash"]
    decide(worker, client, seam.tenant, run_id, card["tool_call_id"], approve=False)
    finish(seam, worker, run_id)


def test_an_unattended_run_denies_a_proposal_and_asks_no_one(seam, worker, client):
    from eap_run_store import EvalStore

    store = EvalStore(worker.engine)
    suite = store.create_suite(seam.tenant, seam.agent_id, "smoke", evaluators=[{"kind": "contains", "value": "x"}])
    store.add_case(seam.tenant, suite.id, {"name": "c0", "input": "hi"})
    parent = uuid.uuid4()
    worker.run_store.create_eval_run(
        seam.tenant, seam.agent_id, 1, suite.id, store.snapshot(seam.tenant, suite.id).canonical_json(), parent)
    child = uuid.uuid4()
    prompt = json.dumps({"tool": "operations__propose", "args": {
        "operation": "test.touch", "args": {"thing_id": "thing-1"}, "why": "It is needed."}})
    worker.run_store.create_child_agent_run(seam.tenant, seam.agent_id, 1, prompt, child, parent, "case")
    enqueue_run(client, worker.run_store, tenant_id=seam.tenant, spec=seam.spec, input_text=prompt,
                app_version=APP_VERSION, run_id=child, agent_id=uuid.UUID(seam.agent_id), create_row=False)
    run = wait_terminal(worker.run_store, seam.tenant, child)
    assert run["status"] == "completed", run["error"]
    assert run["output"] == f"Tool operations__propose outcome=denied content={EVAL_DENIED_MESSAGE}"
    assert asked(worker, child) == []
    assert seam.world.sql("SELECT count(*) FROM operation_proposals WHERE tenant_id = :t", t=seam.tenant)[0][0] == 0


def tier3_agent(seam) -> str:
    """An agent whose spec names the tier 3 entry (it is offered only so); its approvals last the default day."""
    agent_id = seam.world.publish_agent(seam.headers, bot_spec())
    allow(SimpleNamespace(world=seam.world, agent_id=agent_id), "test.touch", "test.touch3")
    return agent_id


def propose_prompt(*operations: str) -> str:
    calls = [{"tool": "operations__propose", "args": {
        "operation": op, "args": {"thing_id": f"thing-{i}"}, "why": "It is needed."}} for i, op in enumerate(operations)]
    return json.dumps({"calls": calls})


def proposing_many(seam, worker, client, *operations: str) -> uuid.UUID:
    run_id, agent = uuid.uuid4(), uuid.UUID(tier3_agent(seam))
    prompt = propose_prompt(*operations)
    worker.run_store.create_run(seam.tenant, agent, 1, prompt, run_id, actor=ALICE)
    return enqueue_run(client, worker.run_store, tenant_id=seam.tenant, spec=bot_spec(), input_text=prompt,
                       app_version=APP_VERSION, run_id=run_id, agent_id=agent, create_row=False)


def when(card: dict[str, Any]) -> float:
    return datetime.fromisoformat(card["deadline"]).timestamp()


def test_a_call_waits_no_longer_than_its_card(seam, worker, client):
    """A one-hour tier 3 card in an agent whose approvals last a day: the waiting event's deadline is the card's."""
    run_id = proposing_many(seam, worker, client, "test.touch3")
    (card,) = wait_waiting(worker, run_id)
    proposal = stored(seam, worker, run_id, card["tool_call_id"])
    assert proposal.tier == 3
    assert when(card) == pytest.approx(proposal.expires_at.timestamp(), abs=0.01)
    assert time.time() + 3000 < when(card) <= time.time() + 3600 + 5
    decide(worker, client, seam.tenant, run_id, card["tool_call_id"], approve=False)
    finish(seam, worker, run_id)


def test_a_card_that_lasts_the_agents_timeout_keeps_it(seam, worker, client):
    run_id = proposing_many(seam, worker, client, "test.touch")
    (card,) = wait_waiting(worker, run_id)
    assert time.time() + 23 * 3600 < when(card) <= time.time() + 24 * 3600 + 5
    decide(worker, client, seam.tenant, run_id, card["tool_call_id"], approve=False)
    finish(seam, worker, run_id)


def test_a_batch_takes_the_earliest_deadline(seam, worker, client):
    run_id = proposing_many(seam, worker, client, "test.touch", "test.touch3")
    first, second = wait_waiting(worker, run_id, count=2)
    assert first["deadline"] == second["deadline"]  # one deadline per batch
    assert time.time() + 3000 < when(first) <= time.time() + 3600 + 5  # the tier 3 card's hour, not the day
    for card in (first, second):
        decide(worker, client, seam.tenant, run_id, card["tool_call_id"], approve=False)
    finish(seam, worker, run_id)


def test_a_card_that_expires_is_denied_as_timed_out_and_the_body_does_not_run(seam, worker, client, monkeypatch):
    from eap_api.services.operations import card as card_module

    monkeypatch.setattr(card_module, "TIER3_EXPIRY_SECONDS", 3)  # the API runs in this process
    run_id = proposing_many(seam, worker, client, "test.touch3")
    (card,) = wait_waiting(worker, run_id)
    assert when(card) <= time.time() + 4
    run = finish(seam, worker, run_id)
    assert run["output"].startswith("Tool operations__propose outcome=denied"), run["output"]
    proposal = stored(seam, worker, run_id, card["tool_call_id"])
    assert proposal.status != "succeeded"
    assert seam.world.sql(
        "SELECT count(*) FROM audit_log WHERE tenant_id = :t AND action = 'operation.test.touch3'", t=seam.tenant
    )[0][0] == 0
    # A late approval of the expired card is refused by the API.
    with seam.world.rest() as c:
        r = c.post(f"/runs/{run_id}/tool-approvals/{card['tool_call_id']}/approve",
                   json={"card_hash": card["card_hash"]}, headers=seam.headers)
    assert r.status_code >= 400, r.text


@pytest.mark.asyncio
async def test_an_answer_recorded_before_this_change_keeps_the_spec_timeout(monkeypatch):
    """A recorded `eap.operation_assess` answer without `expires_at` (a run that began before this change) sets no
    expiry, so the wait is the agent's; one with it sets the expiry, from the recorded answer on a replay too."""
    from pydantic_ai.tools import ToolDefinition

    from eap_worker.operations_tools import card_expiry

    answers = [{"status": "card", "card_hash": "h", "summary": "s", "proposal_id": "p"},
               {"status": "card", "card_hash": "h", "summary": "s", "proposal_id": "p",
                "expires_at": "2026-12-10T10:00:00+00:00"}]

    async def recorded(*_a: Any, **_k: Any) -> dict[str, Any]:
        return answers.pop(0)

    monkeypatch.setattr(capabilities, "operation_assess_step", recorded)
    from pydantic_ai import ApprovalRequired

    spec = SimpleNamespace(tools=("operations.propose",), approvals=None)
    run = uuid.uuid4()
    ctx = SimpleNamespace(tool_call_approved=False, deps=SimpleNamespace(spec=spec, tenant_id="t", run_id=run))
    args = {"operation": "test.touch", "args": {}, "why": "x"}
    for call_id in ("call_old", "call_new"):
        call = ToolCallPart("operations__propose", args, tool_call_id=call_id)
        with pytest.raises(ApprovalRequired):
            await SpecCapability().after_tool_validate(ctx, call=call, tool_def=ToolDefinition(name="operations__propose"), args=args)
    assert card_expiry(str(run), "call_old") is None
    assert card_expiry(str(run), "call_new") == datetime.fromisoformat("2026-12-10T10:00:00+00:00").timestamp()


@pytest.mark.asyncio
async def test_a_call_id_the_decide_route_cannot_address_is_left_to_the_api(monkeypatch):
    """No card is written for it (the card could not be addressed); the call then runs, and the API refuses it."""
    async def never(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AssertionError("the API was asked to write a card for a call that cannot be approved")

    monkeypatch.setattr(capabilities, "operation_assess_step", never)
    from pydantic_ai.tools import ToolDefinition

    spec = SimpleNamespace(tools=("operations.propose",), approvals=None)
    ctx = SimpleNamespace(tool_call_approved=False, deps=SimpleNamespace(
        spec=spec, tenant_id="t", run_id=uuid.uuid4()))
    args = {"operation": "test.touch", "args": {}, "why": "x"}
    call = ToolCallPart("operations__propose", args, tool_call_id="has a space")
    tool_def = ToolDefinition(name="operations__propose")
    assert await SpecCapability().after_tool_validate(ctx, call=call, tool_def=tool_def, args=args) == args


@pytest.mark.asyncio
async def test_an_approved_proposal_is_not_assessed_again(monkeypatch):
    async def never(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AssertionError("an approved call was assessed again")

    monkeypatch.setattr(capabilities, "operation_assess_step", never)
    from pydantic_ai.tools import ToolDefinition

    spec = SimpleNamespace(tools=("operations.propose",), approvals=None)
    ctx = SimpleNamespace(tool_call_approved=True, deps=SimpleNamespace(
        spec=spec, tenant_id="t", run_id=uuid.uuid4()))
    args = {"operation": "test.touch", "args": {}, "why": "x"}
    call = ToolCallPart("operations__propose", args, tool_call_id="call_1")
    assert await SpecCapability().after_tool_validate(
        ctx, call=call, tool_def=ToolDefinition(name="operations__propose"), args=args) == args
