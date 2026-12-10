"""Operation cards, the proposing half (`POST /api/v1/agent-operations/{find,assess,result}`): what a live run with
`operations.propose` may ask for, the card the platform writes for it, and every refusal. Nothing changes here: the
approving half is `test_operation_approval.py`.

The operation is a private entry (`test.touch`) registered for the test, so these tests do not depend on a domain."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from eap_run_store import OperationProposalStore
from eap_run_store.actor import RunActor
from eap_schemas.operations import Card, InputField, card_hash, plain_text

from eap_api.services.errors import Conflict, Forbidden, NotFound
from eap_api.services.operations.card import bounded_name, studio_target
from eap_api.services.operations.registry import OPERATIONS, Facts, NeedsStudio, Outcome

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .operation_probes import allow
from .run_helpers import requires_pg
from .test_agent_workflows import ALICE, Bot, cleanup, key_run, make_bot  # noqa: F401 - fixtures

pytestmark = requires_pg


class TouchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thing_id: str = Field(min_length=1, max_length=60)
    agent_id: str | None = None


class Touch:
    """`thing_id` prefixes steer it: hidden-* is not readable, denied-* is not the proposer's to do, studio-* is for a
    person in Studio, refused-* is a refusal of the service."""

    id = "test.touch"
    tier = 2
    summary = "Touch a thing"
    args = TouchArgs
    inputs: tuple = ()
    self_only = False

    def describe(self, ctx, args):
        if args.thing_id.startswith("hidden-"):
            raise NotFound("Thing not found")
        if args.thing_id.startswith("refused-"):
            raise Conflict("already touched", code="already_touched")
        if args.thing_id.startswith("forbidden-"):
            raise Forbidden("not yours", code="forbidden")
        if args.thing_id.startswith("studio-"):
            raise NeedsStudio("/workflows/x")
        name = bounded_name(args.thing_id)
        return Facts(
            title=f"Touch '{name}'", target=studio_target("workflow", args.thing_id, name), effects=("it is touched",),
            undo="cannot be undone", needs=("touch on the thing",),
        )

    def subject(self, ctx, args):
        return {"thing_id": args.thing_id}

    def authorize(self, ctx, args):
        if args.thing_id.startswith("denied-"):
            raise Forbidden("not yours", code="forbidden")

    def execute(self, ctx, actor, args, inputs):
        return Outcome("succeeded", None, None, {})


@pytest.fixture(autouse=True)
def touch(monkeypatch):
    monkeypatch.setitem(OPERATIONS._ops, "test.touch", Touch())


@pytest.fixture(autouse=True)
def clean_proposals(world):  # noqa: F811
    yield
    for t in world.tenants:
        world.sql("DELETE FROM operation_proposals WHERE tenant_id = :t", t=t)


def proposer(world, secret, tools=("operations.propose",)) -> Bot:  # noqa: F811
    """A Bot whose published version lists `operations.propose` (the tool is declared with the worker's toolset)."""
    bot = make_bot(world, secret, tools=("clock.now",))
    world.sql(
        "UPDATE agent_versions SET spec = jsonb_set(spec, '{tools}', CAST(:tools AS jsonb)) WHERE agent_id = :a",
        tools=str(list(tools)).replace("'", '"'), a=bot.agent_id,
    )
    return bot


@pytest.fixture
def bot(world, secrets_key, cleanup):  # noqa: F811
    return proposer(world, secrets_key)


def post(bot: Bot, path: str, args=None, *, call: str | None = None, run_id: str | None = None, token: str | None = None):
    with bot.world.rest() as c:
        return c.post(f"/agent-operations/{path}", json={"args": args or {}, "tool_call_id": call},
                      headers={"Authorization": f"Bearer {token or bot.token(run_id)}"})


def ok(bot: Bot, path: str, args=None, **kw):
    r = post(bot, path, args, **kw)
    assert r.status_code == 200, r.text
    return r.json()["result"]


def refused_http(bot: Bot, path: str, args=None, **kw) -> tuple[int, str]:
    r = post(bot, path, args, **kw)
    assert r.status_code >= 400, r.text
    body = r.json()
    detail = body.get("detail")
    return r.status_code, str(body.get("code") or (detail.get("code") if isinstance(detail, dict) else None))


def propose(bot: Bot, thing: str = "thing-1", why: str = "It is needed.", call: str | None = None, **kw):
    call = call or uuid.uuid4().hex
    args = {"operation": "test.touch", "args": {"thing_id": thing}, "why": why}
    return call, ok(bot, "assess", args, call=call, **kw)


def stored(bot: Bot, call: str, run_id: str | None = None):
    return OperationProposalStore(bot.world.app.state.database_engine).get(bot.tenant, run_id or bot.run_id, call)


def in_conversation(bot: Bot, run_id: str, conversation: str | None = None) -> str:
    from eap_run_store import RunStore

    conv = conversation or RunStore(bot.world.app.state.database_engine).create_conversation(
        bot.tenant, uuid.UUID(bot.agent_id))[0]["id"]
    bot.world.sql(
        "UPDATE runs SET conversation_id = CAST(:c AS varchar), turn = (SELECT coalesce(max(turn), 0) + 1 FROM runs WHERE conversation_id = CAST(:c AS varchar))"
        " WHERE id = :r", c=conv, r=run_id)
    return conv


# ----------------------------------------------------------------------------------------------------- the card


def test_a_card_is_stored_with_its_hash_and_complete_summary(bot):
    call, answer = propose(bot, why="The Bot needs it.")
    assert answer["status"] == "card"
    row = stored(bot, call)
    assert (row.status, row.operation, row.tier, row.acts_for) == ("open", "test.touch", 2, "alice")
    card = Card.model_validate(row.card)
    assert card_hash(card) == row.card_hash == answer["card_hash"]
    assert answer["summary"] == row.summary == plain_text(card)
    assert "The Bot says: The Bot needs it." in answer["summary"] and "it is touched" in answer["summary"]
    assert (card.requested_by.agent_id, card.requested_by.subject, card.requested_by.run_id) == (
        bot.agent_id, "alice", bot.run_id)
    assert card.target.kind == "workflow" and card.expires_at > datetime.now(timezone.utc)
    assert answer["proposal_id"] == str(row.id)
    assert ok(bot, "result", call=call)["status"] == "pending"  # nobody decided yet


def test_assess_twice_for_one_call_keeps_the_first_card(bot):
    call, first = propose(bot, why="First reason.")
    _, second = propose(bot, thing="another-thing", why="Second reason.", call=call)
    assert second == first
    assert "First reason." in stored(bot, call).summary


class TouchThree(Touch):
    """Tier 3: its card lasts an hour, whatever the agent's approval timeout is."""

    id = "test.touch3"
    tier = 3
    inputs = (InputField(name="confirm", kind="confirm_name", label="Type the name to confirm"),)


def test_a_card_answer_has_its_expiry(bot, monkeypatch):
    call, answer = propose(bot)
    row = stored(bot, call)
    stamp = datetime.fromisoformat(answer["expires_at"])
    assert stamp.tzinfo is not None and stamp == row.expires_at == Card.model_validate(row.card).expires_at
    # The same answer for the same call, and a card of tier 2 lasts the agent's timeout (a day by default).
    assert propose(bot, call=call)[1]["expires_at"] == answer["expires_at"]
    assert timedelta(hours=23) < stamp - datetime.now(timezone.utc) <= timedelta(hours=24)
    # A refusal has no card, so no expiry.
    _, refused = propose(bot, thing="refused-1")
    assert refused["status"] == "refused" and "expires_at" not in refused
    # A tier 3 card lasts an hour at most, and its answer says so.
    monkeypatch.setitem(OPERATIONS._ops, "test.touch3", TouchThree())
    allow(bot, "test.touch3")
    call3 = uuid.uuid4().hex
    answer3 = ok(bot, "assess", {"operation": "test.touch3", "args": {"thing_id": "thing-3"}, "why": "It is needed."}, call=call3)
    assert answer3["status"] == "card", answer3
    left = datetime.fromisoformat(answer3["expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(minutes=59) < left <= timedelta(hours=1)
    assert datetime.fromisoformat(answer3["expires_at"]) == stored(bot, call3).expires_at


def test_unknown_operation_invalid_arguments_and_oversized_args_are_refused_without_a_card(bot):
    def attempt(args: dict) -> dict:
        call = uuid.uuid4().hex
        answer = ok(bot, "assess", args, call=call)
        row = stored(bot, call)
        assert answer["status"] == "refused" and row.status == "refused" and row.card is None and row.args == {}
        assert ok(bot, "result", call=call) == {
            "status": "refused", "code": answer["code"], "message": answer["message"], "ids": {}}
        return answer

    good = {"operation": "test.touch", "args": {"thing_id": "t"}, "why": "w"}
    assert attempt({**good, "operation": "no.such.op"})["code"] == "unknown_operation"
    assert attempt({**good, "args": {}})["code"] == "invalid_arguments"
    assert attempt({**good, "args": {"thing_id": "t", "extra": 1}})["code"] == "invalid_arguments"
    assert attempt({**good, "why": "x" * 501})["code"] == "invalid_arguments"
    assert attempt({**good, "why": ""})["code"] == "invalid_arguments"
    assert attempt({**good, "surprise": True})["code"] == "invalid_arguments"
    assert attempt({**good, "args": {"thing_id": "t", "agent_id": "x" * 20_000}})["code"] == "invalid_arguments"
    assert attempt({**good, "why": "bad\u0000text"})["code"] == "invalid_arguments"


def test_a_target_the_proposer_cannot_read_is_not_found(bot):
    call, answer = propose(bot, thing="hidden-1")
    assert answer["status"] == "refused" and answer["code"] == "not_found"
    assert stored(bot, call).card is None


def test_a_proposer_without_the_right_still_gets_a_card_that_says_so(bot):
    call, answer = propose(bot, thing="denied-1")
    assert answer["status"] == "card"
    card = Card.model_validate(stored(bot, call).card)
    assert card.needs == ("touch on the thing",) and card.requested_by.subject == "alice"
    assert any("may not do this themselves" in w for w in card.warnings)
    assert "may not do this themselves" in answer["summary"]


def test_a_refusal_of_a_service_and_needs_studio_are_refusals_with_their_codes(bot):
    assert propose(bot, thing="refused-1")[1] == {"status": "refused", "code": "already_touched", "message": "already touched"}
    studio = propose(bot, thing="studio-1")[1]
    assert (studio["status"], studio["code"]) == ("refused", "needs_studio") and "/workflows/x" in studio["message"]


def test_a_forbidden_refusal_leaves_an_audit_row(bot):
    assert propose(bot, thing="forbidden-1")[1]["code"] == "forbidden"
    rows = bot.world.sql("SELECT action, outcome, run_id FROM audit_log WHERE tenant_id = :t AND action = 'operation.test.touch'",
                         t=bot.tenant)
    assert [tuple(r) for r in rows] == [("operation.test.touch", "denied", bot.run_id)]


def test_schedule_and_eval_runs_propose_nothing(bot):
    from eap_run_store import RunStore

    nobody = bot.new_run(RunActor(kind="service", subject="sched-1"))
    assert refused_http(bot, "assess", {"operation": "test.touch", "args": {"thing_id": "t"}, "why": "w"}, call="c1",
                        run_id=nobody) == (403, "no_actor")
    root = bot.new_run(ALICE)
    child = uuid.uuid4()
    RunStore(bot.world.app.state.database_engine).create_child_agent_run(
        bot.tenant, bot.agent_id, 1, "hi", child, root, "s1")  # type: ignore[arg-type]
    bot.world.sql(
        "UPDATE runs SET kind = 'eval', eval_suite_id = :s, eval_suite_hash = 'h' WHERE id = :r", s=str(uuid.uuid4()), r=root)
    assert refused_http(bot, "assess", {"operation": "test.touch", "args": {"thing_id": "t"}, "why": "w"}, call="c1",
                        run_id=str(child)) == (403, "eval_run")
    assert stored(bot, "c1", str(child)) is None


def test_key_without_manage_is_refused(bot):
    args = {"operation": "test.touch", "args": {"thing_id": "t"}, "why": "w"}
    _, _, read_only = key_run(bot, "mcp")
    assert refused_http(bot, "assess", args, call="c1", run_id=read_only) == (403, "scope_required")
    _, _, manager = key_run(bot, "manage")
    assert ok(bot, "assess", args, call="c1", run_id=manager)["status"] == "card"


def test_limit_of_three_open_per_conversation_and_ten_per_run(bot):
    conv = in_conversation(bot, bot.run_id)
    for n in range(3):
        assert propose(bot, thing=f"t{n}")[1]["status"] == "card"
    fourth = propose(bot, thing="t3")[1]
    assert (fourth["status"], fourth["code"]) == ("refused", "too_many_open_proposals")
    other = bot.new_run(ALICE)  # another run of the same conversation shares the limit
    in_conversation(bot, other, conv)
    assert propose(bot, thing="t4", run_id=other)[1]["code"] == "too_many_open_proposals"
    free = bot.new_run(ALICE)  # a run with no conversation has only the run limit
    for n in range(10):
        assert propose(bot, thing=f"r{n}", run_id=free)[1]["status"] == "card"
    assert propose(bot, thing="r10", run_id=free)[1]["code"] == "run_proposal_limit"


def test_a_denied_operation_cannot_be_proposed_again_with_the_same_arguments_in_that_conversation(bot):
    conv = in_conversation(bot, bot.run_id)
    call, _ = propose(bot, thing="t1")
    engine = bot.world.app.state.database_engine
    with Session(engine) as session, session.begin():
        OperationProposalStore(engine).close(
            session, bot.tenant, bot.run_id, call, "denied", "A person denied this.", datetime.now(timezone.utc))
    again = propose(bot, thing="t1")[1]
    assert (again["status"], again["code"]) == ("refused", "denied_before")
    assert propose(bot, thing="t2")[1]["status"] == "card"  # other arguments
    elsewhere = bot.new_run(ALICE)
    in_conversation(bot, elsewhere)  # another conversation
    assert propose(bot, thing="t1", run_id=elsewhere)[1]["status"] == "card"
    assert conv


def test_self_target_is_refused(bot):
    call = uuid.uuid4().hex
    answer = ok(bot, "assess", {"operation": "test.touch", "args": {"thing_id": "t", "agent_id": bot.agent_id}, "why": "w"},
                call=call)
    assert (answer["status"], answer["code"]) == ("refused", "self_target")
    assert propose(bot, thing="u")[1]["status"] == "card"


def test_find_lists_the_operations_with_their_schemas_and_honours_the_agents_allow_list(bot):
    found = ok(bot, "find")["operations"]
    touch = next(o for o in found if o["id"] == "test.touch")
    assert touch["tier"] == 2 and "thing_id" in touch["args_schema"]["properties"]
    assert [o["id"] for o in ok(bot, "find", {"query": "touch"})["operations"]] == ["test.touch"]
    assert ok(bot, "find", {"query": "nonsense words"})["operations"] == []
    bot.world.sql(
        "UPDATE agent_versions SET spec = jsonb_set(spec, '{operations}', '{\"allow\": [\"run.cancel\"]}') WHERE agent_id = :a",
        a=bot.agent_id)
    assert "test.touch" not in {o["id"] for o in ok(bot, "find")["operations"]}
    call, answer = propose(bot)  # not offered, so not proposable
    assert answer["code"] == "unknown_operation"
    assert refused_http(bot, "find", {"surprise": 1})[0] == 422


def test_result_of_a_refused_call_is_the_refusal(bot):
    call, answer = propose(bot, thing="hidden-1")
    assert ok(bot, "result", call=call) == {"status": "refused", "code": "not_found", "message": answer["message"], "ids": {}}
    assert ok(bot, "result", call="never-assessed")["code"] == "not_found"
    assert refused_http(bot, "result")[0] == 422  # no tool call id


def test_proposals_are_tenant_scoped(world, secrets_key, cleanup):  # noqa: F811
    mine, theirs = proposer(world, secrets_key), proposer(world, secrets_key)
    call, _ = propose(mine)
    assert ok(theirs, "result", call=call)["code"] == "not_found"
    assert stored(theirs, call) is None
    assert refused_http(theirs, "result", call=call, token=mine.token(tenant=theirs.tenant))[0] == 401
