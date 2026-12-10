"""Approving an operation card (design: "Studio operations as cards", 4.4 and 4.5): the approval rules in the spec's order
and what the approver's own request does. Every test drives the REST route a person's client calls, with a run, a waiting
approval and a stored proposal (written by the real `assess` route) for an entry registered for the test, and once with
the real `run.cancel`.

    rule 1  a person with `approve` on the Bot's agent      (existing; a denial needs only this)
    rule 2  `card_hash` equals the stored one                (409 `card_required`)
    rule 4  `self_only`: the person the run acts for         (403)
    rule 5  the approver's own right, and on what it grants  (403, nothing written)
    rule 6  the subject now equals the subject then          (409 `changed_since_card`, the proposal is `stale`)

Rules 3 (tier 3) and 7 (inputs) are not built in phase 1: no entry is tier 3 or takes an input (`register` refuses both).
The claim and the execution: one approval wins and the change is made once, in the approver's request, with the approver's
`Access`; a crash after the claim reads `outcome_unknown` and is never re-run."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import BaseModel, ConfigDict

from eap_run_store import EventLog, OperationProposalStore, RunStore
from eap_schemas.operations import LEASE_SECONDS

from eap_api.services.agent_grants import PublishGrants
from eap_api.services.errors import Conflict, Forbidden
from eap_api.services.operations.executor import OperationExecutor
from eap_api.services.operations.registry import OPERATIONS, Facts, Outcome

from .conftest import get_auth_header
from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import ALICE, cleanup  # noqa: F401 - fixtures
from .test_operation_run_cancel import status_of
from .test_operations_assess import bot, clean_proposals, ok, proposer, stored  # noqa: F401 - fixtures

pytestmark = requires_pg

STATE: dict = {}


class ThingArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thing_id: str


class Thing:
    """A private entry: `STATE` says what it does, and records who it ran as."""

    id = "test.thing"
    tier = 2
    summary = "Change a thing"
    args = ThingArgs
    inputs: tuple = ()
    self_only = False
    with_grants = False

    def describe(self, ctx, args):
        from eap_api.services.operations.card import studio_target

        return Facts(
            title=f"Change '{args.thing_id}'", target=studio_target("workflow", args.thing_id, args.thing_id),
            effects=("it is changed",), undo="cannot be undone",
            grants={"newly_uses": {"mcp_servers": ["Files"], "secrets": []}} if self.with_grants else None,
        )

    def subject(self, ctx, args):
        return {"thing_id": args.thing_id, "version": STATE["version"]}

    def authorize(self, ctx, args):
        if ctx.access.principal.subject in STATE["denied"]:
            raise Forbidden("You may not change this.", code="forbidden")

    def execute(self, ctx, actor, args, inputs):
        STATE["wakes_at_execute"].append(len(STATE["world"].fake.sent))
        time.sleep(STATE["delay"])
        STATE["executed"].append((actor, ctx.access.principal.subject, ctx.access.principal.tenant_id, args.thing_id))
        failure = STATE["fail"]
        if isinstance(failure, BaseException):
            raise failure
        return Outcome("succeeded", None, "The thing was changed.", {"thing": args.thing_id})


class OnlyMe(Thing):
    id = "test.only_me"
    self_only = True


class Granting(Thing):
    id = "test.granting"
    with_grants = True

    def grant_plans(self, ctx, args):
        yield PublishGrants("agent", "a1", mcp_servers=({"id": "s1", "name": "Files"},),
                            can_approve=ctx.access.principal.subject in STATE["admins"])


class GrantingWithoutAnAnswer(Thing):
    id = "test.granting_silently"
    with_grants = True


@pytest.fixture(autouse=True)
def entries(monkeypatch, world):  # noqa: F811
    STATE.clear()
    STATE.update(world=world, admins={"alice"}, version=1, executed=[], denied={"nobody"}, fail=None, delay=0.0,
                 wakes_at_execute=[])
    for entry in (Thing(), OnlyMe(), Granting(), GrantingWithoutAnAnswer()):
        monkeypatch.setitem(OPERATIONS._ops, entry.id, entry)


# ------------------------------------------------------------------------------------------------------ helpers


def wait_for_approval(bot, call: str, summary: str, run_id: str | None = None) -> None:
    """The approval card the worker opens once `assess` answered `card` (Task 6.3 does it for real)."""
    EventLog(bot.world.app.state.database_engine).append_approval_waiting(
        bot.tenant, run_id or bot.run_id, "tool", call,
        {"tool_call_id": call, "tool_name": "operations__propose", "args": {}, "summary": summary,
         "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), "workflow_id": run_id or bot.run_id},
    )


def open_card(bot, operation: str = "test.thing", args: dict | None = None, *, run_id: str | None = None):
    call = uuid.uuid4().hex
    answer = ok(bot, "assess", {"operation": operation, "args": args or {"thing_id": "t1"}, "why": "It is needed."},
                call=call, run_id=run_id)
    assert answer["status"] == "card", answer
    wait_for_approval(bot, call, answer["summary"], run_id)
    return call, answer["card_hash"]


def decide(bot, call: str, action: str = "approve", card_hash: str | None = None, *, headers=None, run_id: str | None = None):
    body = {"card_hash": card_hash} if card_hash is not None else {}
    with bot.world.rest() as c:
        return c.post(f"/runs/{run_id or bot.run_id}/tool-approvals/{call}/{action}", json=body,
                      headers=headers or bot.headers)


def person(bot, user: str) -> dict:
    return get_auth_header(bot.tenant, user)


def proposal(bot, call: str, run_id: str | None = None):
    return stored(bot, call, run_id)


def decision_event(bot, call: str, run_id: str | None = None):
    return EventLog(bot.world.app.state.database_engine).get_event(
        bot.tenant, uuid.UUID(run_id or bot.run_id), f"tool:{call}:approval:decision")


def audit(bot) -> list[tuple]:
    rows = bot.world.sql(
        "SELECT action, outcome, actor_subject, run_id, detail FROM audit_log WHERE tenant_id = :t"
        " AND (action LIKE 'operation.%' OR action = 'approval_decision') ORDER BY at, id", t=bot.tenant)
    return [tuple(r) for r in rows]


def result_for_the_run(bot, call: str, run_id: str | None = None):
    return ok(bot, "result", call=call, run_id=run_id)


# ------------------------------------------------------------------------------------------------- rule 2


def test_approving_without_card_hash_is_409_card_required_and_writes_nothing(bot):
    call, _ = open_card(bot)
    r = decide(bot, call)
    assert r.status_code == 409 and r.json()["code"] == "card_required", r.text
    assert decision_event(bot, call) is None and proposal(bot, call).status == "open"
    assert STATE["executed"] == [] and bot.world.fake.sent == []
    assert result_for_the_run(bot, call)["status"] == "pending"
    assert [(a, o) for a, o, *_ in audit(bot)] == [("approval_decision", "denied")]  # the refused attempt, nothing else


def test_wrong_card_hash_is_409_card_required(bot):
    call, card_hash = open_card(bot)
    for wrong in ("0" * 64, card_hash[:-1] + ("0" if card_hash[-1] != "0" else "1"), card_hash.upper(), "x"):
        r = decide(bot, call, card_hash=wrong)
        assert r.status_code == 409 and r.json()["code"] == "card_required", (wrong, r.text)
    other, other_hash = open_card(bot, args={"thing_id": "t2"})  # the hash of another card is no better
    assert decide(bot, call, card_hash=other_hash).status_code == 409
    assert decision_event(bot, call) is None and STATE["executed"] == [] and proposal(bot, call).status == "open"


# ------------------------------------------------------------------------------------------- the happy path


def test_happy_path_executes_once_with_the_approvers_identity(bot):
    call, card_hash = open_card(bot)
    bob = person(bot, "bob")
    r = decide(bot, call, card_hash=card_hash, headers=bob)  # not alice, who the run acts for
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"] == "approved" and body["decided_by"] == "bob" and body["notified"] is True
    assert body["operation"] == {"status": "succeeded", "code": None, "message": "The thing was changed.",
                                 "ids": {"thing": "t1"}}
    # The change was made by the approver, in their own request, under their own access.
    assert STATE["executed"] == [("bob", "bob", bot.tenant, "t1")]
    # The run was woken after the change, never before (it wakes to read the result).
    assert STATE["wakes_at_execute"] == [0] and len(bot.world.fake.sent) == 1
    row = proposal(bot, call)
    assert (row.status, row.approver, row.ids) == ("succeeded", "bob", {"thing": "t1"})
    assert result_for_the_run(bot, call) == {
        "status": "succeeded", "code": None, "message": "The thing was changed.", "ids": {"thing": "t1"}}
    assert decision_event(bot, call).type == "tool_approved"


def test_the_real_run_cancel_is_carried_out_from_a_card(bot):
    target = bot.new_run(ALICE)
    call = uuid.uuid4().hex
    answer = ok(bot, "assess", {"operation": "run.cancel", "args": {"run_id": target}, "why": "It is stuck."}, call=call)
    wait_for_approval(bot, call, answer["summary"])
    r = decide(bot, call, card_hash=answer["card_hash"])
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert status_of(bot, target) == ("failed", "run_cancelled")
    assert result_for_the_run(bot, call)["ids"] == {"run_id": target}
    assert ("operation.run.cancel", "success") == audit(bot)[-1][:2]


# ------------------------------------------------------------------------------------------------- rule 5


def test_approver_without_the_right_is_403_nothing_written_and_audited(bot):
    STATE["denied"] = {"bob"}
    call, card_hash = open_card(bot)
    r = decide(bot, call, card_hash=card_hash, headers=person(bot, "bob"))
    assert r.status_code == 403, r.text
    assert proposal(bot, call).status == "open" and decision_event(bot, call) is None
    assert STATE["executed"] == [] and bot.world.fake.sent == []
    assert [(a, o, s) for a, o, s, *_ in audit(bot)] == [("approval_decision", "denied", "bob")]
    # Nothing was spent: someone who may still approves the same card.
    assert decide(bot, call, card_hash=card_hash).status_code == 200 and len(STATE["executed"]) == 1


def test_a_card_with_grants_needs_an_admin_to_approve(bot):
    call, card_hash = open_card(bot, "test.granting")
    r = decide(bot, call, card_hash=card_hash, headers=person(bot, "bob"))
    assert r.status_code == 403 and r.json()["code"] == "grant_approval_required", r.text
    assert proposal(bot, call).status == "open" and STATE["executed"] == []
    assert decide(bot, call, card_hash=card_hash).status_code == 200  # alice is an admin here
    assert [e[1] for e in STATE["executed"]] == ["alice"]


def test_a_card_with_grants_its_operation_cannot_explain_is_refused_for_everyone(bot):
    call, card_hash = open_card(bot, "test.granting_silently")
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 403 and r.json()["code"] == "grant_approval_required", r.text
    assert STATE["executed"] == [] and proposal(bot, call).status == "open"


# ------------------------------------------------------------------------------------------------- rule 4


def test_self_only_requires_the_person_the_run_acts_for(bot):
    call, card_hash = open_card(bot, "test.only_me")
    r = decide(bot, call, card_hash=card_hash, headers=person(bot, "bob"))
    assert r.status_code == 403 and r.json()["code"] == "self_only_needs_the_person", r.text
    assert proposal(bot, call).status == "open" and STATE["executed"] == [] and decision_event(bot, call) is None
    assert decide(bot, call, card_hash=card_hash).status_code == 200  # alice is who the run acts for
    assert [e[0] for e in STATE["executed"]] == ["alice"]


# ------------------------------------------------------------------------------------------------- rule 6


def test_changed_since_card_closes_the_proposal_stale_and_tells_the_run(bot):
    call, card_hash = open_card(bot)
    STATE["version"] = 2  # what the card depends on changed after it was written
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert STATE["executed"] == []
    assert proposal(bot, call).status == "stale"
    event = decision_event(bot, call)
    assert event.type == "tool_denied" and event.data["decided_by"] == "system"
    assert "changed before it was approved" in event.data["comment"]  # what the run reads
    result = result_for_the_run(bot, call)
    assert (result["status"], result["code"]) == ("refused", "changed_since_card")
    assert decide(bot, call, card_hash=card_hash).status_code == 409  # closed: not decided again


def test_a_run_cancel_card_whose_target_ended_is_stale_not_a_failure(bot):
    target = bot.new_run(ALICE)
    call = uuid.uuid4().hex
    answer = ok(bot, "assess", {"operation": "run.cancel", "args": {"run_id": target}, "why": "Stuck."}, call=call)
    wait_for_approval(bot, call, answer["summary"])
    assert RunStore(bot.world.app.state.database_engine).finish_with_end(
        bot.tenant, uuid.UUID(target), "completed", output="{}")
    r = decide(bot, call, card_hash=answer["card_hash"])
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert proposal(bot, call).status == "stale" and status_of(bot, target) == ("completed", None)


def test_a_target_that_vanished_is_changed_since_card_not_a_500(bot):
    call, card_hash = open_card(bot)

    def gone(self, ctx, args):
        from eap_api.services.errors import NotFound

        raise NotFound("Thing not found")

    Thing.subject, original = gone, Thing.subject
    try:
        r = decide(bot, call, card_hash=card_hash)
    finally:
        Thing.subject = original
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert proposal(bot, call).status == "stale" and STATE["executed"] == []


# ------------------------------------------------------------------------------------ once, and at most once


def test_double_approval_executes_once(bot):
    call, card_hash = open_card(bot)
    assert decide(bot, call, card_hash=card_hash).status_code == 200
    again = decide(bot, call, card_hash=card_hash)
    assert again.status_code == 409 and again.json()["detail"] == "tool call is already decided", again.text
    assert decide(bot, call, "deny").status_code == 409
    assert len(STATE["executed"]) == 1 and len(bot.world.fake.sent) == 1


def test_two_clients_approving_concurrently_execute_once(bot):
    STATE["delay"] = 0.5  # the winner is still executing while the other asks
    call, card_hash = open_card(bot)
    answers: list = []
    start = threading.Barrier(2)

    def approve():
        start.wait()
        answers.append(decide(bot, call, card_hash=card_hash).status_code)

    threads = [threading.Thread(target=approve) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(answers) == [200, 409], answers
    assert len(STATE["executed"]) == 1 and proposal(bot, call).status == "succeeded"
    assert len(bot.world.fake.sent) == 1


def test_crash_between_claim_and_result_reads_outcome_unknown(bot, monkeypatch):
    # The process dies after the claim: the entry's result is never recorded.
    monkeypatch.setattr(OperationExecutor, "execute", lambda self, checked, user_id: Outcome("failed", "crashed", None))
    call, card_hash = open_card(bot)
    assert decide(bot, call, card_hash=card_hash).status_code == 200
    assert proposal(bot, call).status == "claimed"
    assert result_for_the_run(bot, call)["status"] == "pending"  # inside the lease it is still being made
    store = OperationProposalStore(bot.world.app.state.database_engine)
    later = datetime.now(timezone.utc) + timedelta(seconds=LEASE_SECONDS + 5)
    unknown = store.read_result(bot.tenant, bot.run_id, call, later)
    assert unknown.status == "outcome_unknown"
    assert "Look at the current state" in unknown.message
    assert proposal(bot, call).status == "unknown"
    # A retried approval is refused, and nothing ever runs the change again.
    monkeypatch.undo()
    assert decide(bot, call, card_hash=card_hash).status_code == 409
    assert STATE["executed"] == []
    assert store.read_result(bot.tenant, bot.run_id, call, later).status == "outcome_unknown"


def test_a_failed_execution_is_failed_not_retried_and_carries_a_code(bot):
    STATE["fail"] = Conflict("The thing is locked.", code="thing_locked")
    call, card_hash = open_card(bot)
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text  # the approval itself was recorded
    assert r.json()["operation"]["code"] == "thing_locked"
    row = proposal(bot, call)
    assert (row.status, row.code, row.message) == ("failed", "thing_locked", "The thing is locked.")
    assert result_for_the_run(bot, call) == {
        "status": "failed", "code": "thing_locked", "message": "The thing is locked.", "ids": {}}
    assert decide(bot, call, card_hash=card_hash).status_code == 409 and len(STATE["executed"]) == 1  # not retried


def test_an_unexpected_failure_says_nothing_about_what_went_wrong(bot):
    STATE["fail"] = RuntimeError("password sk-abcdefghijklmnopqrstuvwxyz0123 refused at db.internal.example")
    call, card_hash = open_card(bot)
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 200, r.text
    assert r.json()["operation"] == {
        "status": "failed", "code": "internal_error", "message": "The change could not be made.", "ids": {}}
    assert "sk-" not in r.text and "internal.example" not in str(proposal(bot, call))
    assert proposal(bot, call).status == "failed"


# ------------------------------------------------------------------------------------------- denial and ended


def test_denying_closes_the_proposal_and_needs_only_rule_1(bot):
    STATE["denied"] = {"bob"}  # bob may not do the change, and may still say no
    call, _ = open_card(bot)
    r = decide(bot, call, "deny", headers=person(bot, "bob"))  # no card_hash needed
    assert r.status_code == 200 and r.json()["decision"] == "denied", r.text
    row = proposal(bot, call)
    assert row.status == "denied" and STATE["executed"] == []
    result = result_for_the_run(bot, call)
    assert (result["status"], result["code"]) == ("refused", "denied")
    assert decision_event(bot, call).type == "tool_denied"
    assert len(bot.world.fake.sent) == 1  # the run is told


def test_a_denial_comment_is_what_the_run_reads(bot):
    call, _ = open_card(bot)
    with bot.world.rest() as c:
        r = c.post(f"/runs/{bot.run_id}/tool-approvals/{call}/deny", json={"comment": "Not this week."}, headers=bot.headers)
    assert r.status_code == 200
    assert result_for_the_run(bot, call)["message"] == "Not this week."


def test_approving_a_card_of_an_ended_run_executes_nothing(bot):
    call, card_hash = open_card(bot)
    assert RunStore(bot.world.app.state.database_engine).finish_with_end(
        bot.tenant, uuid.UUID(bot.run_id), "failed", error="gone")
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 409, r.text
    assert STATE["executed"] == [] and proposal(bot, call).status == "open" and decision_event(bot, call) is None


def test_a_proposal_that_is_not_open_cannot_be_approved(bot):
    refused = uuid.uuid4().hex
    answer = ok(bot, "assess", {"operation": "test.thing", "args": {"thing_id": "hidden-forever"}, "why": "w"}, call=refused)
    assert answer["status"] == "card"
    bot.world.sql("UPDATE operation_proposals SET status = 'refused', card = NULL, card_hash = NULL WHERE tenant_id = :t",
                  t=bot.tenant)
    wait_for_approval(bot, refused, "forged")
    r = decide(bot, refused, card_hash="0" * 64)
    assert r.status_code == 409 and r.json()["code"] == "card_not_open", r.text
    assert STATE["executed"] == []


def test_an_expired_card_cannot_be_claimed(bot):
    call, card_hash = open_card(bot)
    bot.world.sql("UPDATE operation_proposals SET expires_at = now() - interval '1 minute' WHERE tenant_id = :t", t=bot.tenant)
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 409 and r.json()["code"] == "card_not_open", r.text
    assert decision_event(bot, call) is None and STATE["executed"] == []  # nothing recorded, so the timeout can still decide


# ------------------------------------------------------------------------------------------------ audit rows


def test_audit_rows(bot):
    ok_call, ok_hash = open_card(bot, args={"thing_id": "secret-looking-value-1"})
    assert decide(bot, ok_call, card_hash=ok_hash, headers=person(bot, "bob")).status_code == 200
    STATE["fail"] = Conflict("The thing is locked.", code="thing_locked")
    bad_call, bad_hash = open_card(bot, args={"thing_id": "secret-looking-value-2"})
    assert decide(bot, bad_call, card_hash=bad_hash).status_code == 200
    STATE["denied"] = {"carol"}
    refused_call, refused_hash = open_card(bot, args={"thing_id": "secret-looking-value-3"})
    assert decide(bot, refused_call, card_hash=refused_hash, headers=person(bot, "carol")).status_code == 403
    rows = audit(bot)
    assert [(a, o, s) for a, o, s, *_ in rows] == [
        ("approval_decision", "success", "bob"),
        ("operation.test.thing", "success", "bob"),
        ("approval_decision", "success", "alice"),
        ("operation.test.thing", "failed", "alice"),
        ("approval_decision", "denied", "carol"),
    ]
    operation_rows = [r for r in rows if r[0].startswith("operation.")]
    assert [r[3] for r in operation_rows] == [bot.run_id, bot.run_id]  # the Bot's run
    first, second = (r[4] for r in operation_rows)
    assert first["name"] == "test.thing" and first["proposal_id"] == proposal(bot, ok_call).id and first.get("reason") is None
    assert second["reason"] == "thing_locked"
    assert "secret-looking-value" not in str(rows)  # the arguments are not in the audit log


# ------------------------------------------------------------------------------------------ nothing else changes


def test_existing_cards_are_untouched(bot):
    for tool, args in (("send_email", {"to": "x@example.com"}), ("architect__publish_agent", {"id": "no-such-agent"}),
                       ("workflows__publish", {"workflow_id": str(uuid.uuid4())})):
        call = uuid.uuid4().hex
        EventLog(bot.world.app.state.database_engine).append_approval_waiting(
            bot.tenant, bot.run_id, "tool", call,
            {"tool_call_id": call, "tool_name": tool, "args": args,
             "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), "workflow_id": bot.run_id})
        r = decide(bot, call)  # no card_hash: these cards never had one
        assert r.status_code == 200, (tool, r.text)
        assert "operation" not in r.json()
    assert STATE["executed"] == []


def test_a_denial_of_a_card_that_is_not_an_operation_changes_no_proposal(bot):
    call, _ = open_card(bot)
    other = uuid.uuid4().hex
    EventLog(bot.world.app.state.database_engine).append_approval_waiting(
        bot.tenant, bot.run_id, "tool", other,
        {"tool_call_id": other, "tool_name": "send_email", "args": {},
         "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), "workflow_id": bot.run_id})
    assert decide(bot, other, "deny").status_code == 200
    assert proposal(bot, call).status == "open"


def test_cross_tenant_approval_is_not_found(world, secrets_key, cleanup):  # noqa: F811
    mine, theirs = proposer(world, secrets_key), proposer(world, secrets_key)
    call, card_hash = open_card(mine)
    r = decide(mine, call, card_hash=card_hash, headers=theirs.headers)
    assert r.status_code == 404, r.text
    assert STATE["executed"] == [] and proposal(mine, call).status == "open"
