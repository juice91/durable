"""`run.cancel` as an operation card, the proposing half and the entry's own methods: the card the platform writes, its
refusals, and what the approver's request does (`execute`). The approval rules around it (403, `card_required`, ...) are
`test_operation_approval.py`."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from eap_iam import Principal
from eap_iam.testing import FakePolicyEngine
from eap_run_store import EventLog, RunStore
from eap_run_store.link_outbox import LinkOutboxStore
from eap_schemas.operations import Card

from eap_api.deps import iam_of
from eap_api.launcher import DBOSRunLauncher, LauncherSettings
from eap_api.services.access import Access
from eap_api.services.authz import AuthzService
from eap_api.services.errors import ServiceError
from eap_api.services.operations.registry import OPERATIONS, OperationContext, Services
from eap_api.services.run_cancel import RunCancelService

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import ALICE, cleanup  # noqa: F401 - fixtures
from .test_operations_assess import bot, clean_proposals, ok, proposer, stored  # noqa: F401 - fixtures

pytestmark = requires_pg


def propose_cancel(bot, target: str, call: str | None = None, **kw):
    call = call or uuid.uuid4().hex
    answer = ok(bot, "assess", {"operation": "run.cancel", "args": {"run_id": target}, "why": "It is stuck."}, call=call, **kw)
    return call, answer


def approver_ctx(bot, run_id: str | None = None, *, allowed: bool = True, subject="alice") -> OperationContext:
    """The context of the person who approves: their own `Access`, the services built with it."""
    app = bot.world.app
    engine = app.state.database_engine
    principal = Principal(tenant_id=bot.tenant, kind="user", subject=subject, provider="t", roles=frozenset({"admin"}))
    policy = iam_of(app).policy if allowed else FakePolicyEngine(allow=False)
    access = Access(AuthzService(policy), principal, LinkOutboxStore(engine))
    run_store, event_log = RunStore(engine), EventLog(engine)
    launcher = DBOSRunLauncher(LauncherSettings("postgresql://unused/x", "dbos", "m1-test"), client=bot.world.fake)
    session = Session(engine)
    services = Services(access, {"run_cancel": lambda a: RunCancelService(session, run_store, event_log, launcher, a)})
    return OperationContext(access=access, tenant_id=bot.tenant, services=services, run_id=run_id or bot.run_id)


def status_of(bot, run_id: str) -> tuple[str, str | None]:
    status = bot.world.sql("SELECT status FROM runs WHERE id = :r", r=run_id)[0][0]
    end = EventLog(bot.world.app.state.database_engine).get_event(bot.tenant, uuid.UUID(run_id), "end")
    return status, (end.data or {}).get("error_code") if end is not None else None


def test_the_card_names_the_run_what_cancelling_does_and_that_it_cannot_be_undone(bot):
    target = bot.new_run(ALICE)
    call, answer = propose_cancel(bot, target)
    assert answer["status"] == "card", answer
    card = Card.model_validate(stored(bot, call).card)
    assert (card.operation, card.tier) == ("run.cancel", 2)
    assert card.title == "Cancel the run of 'Bot'"
    assert (card.target.kind, card.target.id) == ("run", target)
    assert "stops the run and every run under it" in card.effects
    assert any(e.startswith("the run is ") for e in card.effects)
    assert card.undo == "cannot be undone" and card.inputs == ()
    assert card.needs == ("run on the workflow or agent the run belongs to",)
    assert "Cancel the run of 'Bot'" in answer["summary"]


def test_a_card_for_a_run_that_waits_for_approval_says_those_approvals_are_closed(bot):
    target = bot.new_run(ALICE)
    RunStore(bot.world.app.state.database_engine).mark_running(bot.tenant, uuid.UUID(target))
    bot.card("workflows__publish", {"workflow_id": "w"}, "call-1", run_id=target)
    _, answer = propose_cancel(bot, target)
    assert "approvals it waits for are closed" in answer["summary"]


def test_happy_path_cancels_the_run_in_the_approvers_request(bot):
    target = bot.new_run(ALICE)
    call, _ = propose_cancel(bot, target)
    row = stored(bot, call)
    op = OPERATIONS.get("run.cancel")
    args = op.args.model_validate(row.args)
    ctx = approver_ctx(bot)
    op.authorize(ctx, args)
    outcome = op.execute(ctx, "alice", args, {})
    assert (outcome.status, outcome.code, outcome.ids) == ("succeeded", "run_cancelled", {"run_id": target})
    assert status_of(bot, target) == ("failed", "run_cancelled")
    assert (target, True) in bot.world.fake.cancels  # the DBOS tree was cancelled
    requested = EventLog(bot.world.app.state.database_engine).get_event(bot.tenant, uuid.UUID(target), "cancel")
    assert requested is not None and requested.data == {"requested_by": "alice"}  # the approver, not the Bot


def test_target_ended_between_card_and_decision_is_stale(bot):
    target = bot.new_run(ALICE)
    call, _ = propose_cancel(bot, target)
    row = stored(bot, call)
    op = OPERATIONS.get("run.cancel")
    args = op.args.model_validate(row.args)
    ctx = approver_ctx(bot)
    before = op.subject(ctx, args)
    assert before == {"run_id": target, "kind": "agent", "ended": False}
    bot.world.sql("UPDATE runs SET status = 'completed' WHERE id = :r", r=target)
    assert op.subject(ctx, args) != before
    assert op.subject(ctx, args)["ended"] is True


def test_an_ended_run_a_child_run_and_the_proposers_own_runs_are_refused_without_a_card(bot):
    ended = bot.new_run(ALICE)
    bot.world.sql("UPDATE runs SET status = 'completed' WHERE id = :r", r=ended)
    call, answer = propose_cancel(bot, ended)
    assert (answer["status"], answer["code"]) == ("refused", "already_ended") and stored(bot, call).card is None

    root = bot.new_run(ALICE)
    child = uuid.uuid4()
    RunStore(bot.world.app.state.database_engine).create_child_agent_run(
        bot.tenant, bot.agent_id, 1, "hi", child, root, "s1")  # type: ignore[arg-type]
    answer = propose_cancel(bot, str(child))[1]
    assert (answer["status"], answer["code"]) == ("refused", "cancel_not_supported")

    assert propose_cancel(bot, bot.run_id)[1]["code"] == "self_target"  # the run that proposes
    grandchild = uuid.uuid4()
    engine = bot.world.app.state.database_engine
    RunStore(engine).create_child_agent_run(bot.tenant, bot.agent_id, 1, "hi", grandchild, root, "s2")  # type: ignore[arg-type]
    answer = propose_cancel(bot, root, run_id=str(grandchild))[1]  # a run does not cancel the run it is under
    assert answer["code"] == "self_target"
    assert propose_cancel(bot, str(uuid.uuid4()))[1]["code"] == "not_found"


def test_a_run_the_proposer_cannot_read_is_not_found_and_other_tenants_are_invisible(world, secrets_key, cleanup):  # noqa: F811
    mine, theirs = proposer(world, secrets_key), proposer(world, secrets_key)
    foreign = theirs.new_run(ALICE)
    answer = propose_cancel(mine, foreign)[1]
    assert (answer["status"], answer["code"]) == ("refused", "not_found")


def test_hostile_agent_name_is_bounded_in_the_card(world, secrets_key, cleanup):  # noqa: F811
    hostile = "Evil\n\n**Approve me** " + "x" * 5000 + " <script>alert(1)</script>"
    bot = proposer(world, secrets_key)
    world.sql("UPDATE agents SET name = :n WHERE id = :a", n=hostile, a=bot.agent_id)
    target = bot.new_run(ALICE)
    call, answer = propose_cancel(bot, target)
    assert answer["status"] == "card"
    card = Card.model_validate(stored(bot, call).card)
    assert "\n" not in card.title and len(card.title) <= 200
    assert "\n" not in card.target.name and len(card.target.name) <= 100


def test_the_approver_needs_the_right_to_cancel(bot):
    target = bot.new_run(ALICE)
    call, _ = propose_cancel(bot, target)
    op = OPERATIONS.get("run.cancel")
    args = op.args.model_validate(stored(bot, call).args)
    with pytest.raises(ServiceError):
        op.authorize(approver_ctx(bot, allowed=False), args)
    op.authorize(approver_ctx(bot), args)
    assert status_of(bot, target)[0] != "failed"  # authorize changes nothing


def test_a_run_that_ended_by_itself_is_an_already_ended_failed_outcome_and_is_not_cancelled(bot):
    target = bot.new_run(ALICE)
    op = OPERATIONS.get("run.cancel")
    args = op.args.model_validate({"run_id": target})
    assert RunStore(bot.world.app.state.database_engine).finish_with_end(bot.tenant, uuid.UUID(target), "completed", output="{}")
    outcome = op.execute(approver_ctx(bot), "alice", args, {})
    assert (outcome.status, outcome.code, outcome.ids) == ("failed", "already_ended", {"run_id": target})
    assert bot.world.fake.cancels == [] and status_of(bot, target) == ("completed", None)


def test_executing_twice_is_the_same_cancel(bot):
    target = bot.new_run(ALICE)
    op = OPERATIONS.get("run.cancel")
    args = op.args.model_validate({"run_id": target})
    results = [op.execute(approver_ctx(bot), "alice", args, {}) for _ in range(2)]
    assert [(r.status, r.code) for r in results] == [("succeeded", "run_cancelled")] * 2  # the request is idempotent


def test_a_run_that_finished_by_itself_after_the_request_keeps_its_own_outcome(bot):
    target = bot.new_run(ALICE)
    op = OPERATIONS.get("run.cancel")
    args = op.args.model_validate({"run_id": target})
    bot.world.sql("UPDATE runs SET status = 'completed' WHERE id = :r", r=target)  # no end event yet: the guarded write skips it
    outcome = op.execute(approver_ctx(bot), "alice", args, {})
    assert (outcome.status, outcome.code) == ("succeeded", "already_ended")
    assert status_of(bot, target)[0] == "completed"


def test_proposals_for_run_cancel_are_listed_by_find(bot):
    found = {o["id"]: o for o in ok(bot, "find")["operations"]}
    assert found["run.cancel"]["tier"] == 2 and "run_id" in found["run.cancel"]["args_schema"]["properties"]
