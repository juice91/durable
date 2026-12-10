"""How an input value travels (design: "Studio operations as cards", 4.6 and section 5): in the body of the REST approve
request and nowhere else. MCP `approvals.decide`, AG-UI `resume[]` and a denial refuse it; a malformed body never echoes it;
`InputValues` cannot be printed, pickled or copied into a record."""

from __future__ import annotations

import copy
import pickle

import pytest

from eap_schemas.operations import MAX_INPUT_FIELDS, MAX_INPUT_VALUE_CHARS

from eap_api.ag_ui.input import AgUiInputError, ResumeEntry
from eap_api.ag_ui.resume_entries import interrupt_id, resume_decisions
from eap_api.services.operations.executor import OperationExecutor
from eap_api.services.operations.inputs import InputValues, check_inputs

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .operation_probes import FAKE_VALUE, STATE, allow, probes  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import cleanup, key_run  # noqa: F401 - fixtures
from .test_operation_approval import open_card, proposal
from .test_operations_assess import bot, clean_proposals  # noqa: F401 - fixtures
from .test_tier3_person import approve, executor, mcp_decide


# ------------------------------------------------------------------------------------------------ InputValues (no DB)


def test_input_values_repr_str_pickle_and_copy_hide_or_refuse_the_values():
    values = InputValues({"key": FAKE_VALUE, "other": "x"})
    assert FAKE_VALUE not in repr(values) and FAKE_VALUE not in str(values) and "key" in repr(values)
    assert FAKE_VALUE not in f"{values!r} {values!s}" and values.names() == ("key", "other")
    for attempt in (pickle.dumps, copy.copy, copy.deepcopy):
        with pytest.raises(TypeError):
            attempt(values)
    assert values["key"] == FAKE_VALUE and dict(values) == {"key": FAKE_VALUE, "other": "x"}
    with pytest.raises(TypeError):
        values["key"] = "new"  # type: ignore[index]


def test_scrub_replaces_a_value_and_leaves_short_ones():
    values = InputValues({"key": FAKE_VALUE, "short": "ab", "name": "alpha-bravo"})
    text = f"refused {FAKE_VALUE} and alpha-bravo; ab stays; {FAKE_VALUE}"
    assert values.scrub(text) == "refused [input] and [input]; ab stays; [input]"


@pytest.mark.parametrize("raw", [
    {"key": 1}, {"key": ""}, {"key": "a" * (MAX_INPUT_VALUE_CHARS + 1)}, {"key": "a\x00b"}, {"key": "a\ud800b"},
    {"1bad": "x"}, {"has space": "x"}, {f"f{i}": "x" for i in range(MAX_INPUT_FIELDS + 1)}, ["x"], "x",
])
def test_a_malformed_inputs_object_is_refused_without_repeating_anything(raw):
    with pytest.raises(ValueError) as refused:
        check_inputs(raw)
    assert "bad" not in str(refused.value) and "has space" not in str(refused.value)


def raw_mcp_call(bot, key: str, args: dict) -> tuple[str, bool]:
    """The text of an MCP answer and whether it is an error (an argument the tool lacks is refused by the framework in plain text)."""
    import asyncio

    async def go():
        async with bot.world.session(key) as client:
            result = await client.call_tool("approvals.decide", args, raise_on_error=False)
        return "".join(getattr(c, "text", "") for c in result.content), bool(result.is_error)

    return asyncio.run(go())


# -------------------------------------------------------------------------------------------------- the REST body


@requires_pg
def test_a_malformed_inputs_body_is_422_and_does_not_echo_the_value(bot, probes):
    allow(bot, "test.keyed")
    call, card_hash = open_card(bot, "test.keyed", {"thing_id": "t1"})
    for bad in (
        {"key": 7}, {"key": FAKE_VALUE * 400}, {f"f{i}": FAKE_VALUE for i in range(9)}, {"key": FAKE_VALUE, "bad name": FAKE_VALUE},
        [FAKE_VALUE], FAKE_VALUE,
    ):
        r = approve(bot, call, card_hash, inputs=bad)
        assert r.status_code == 422, (bad if len(str(bad)) < 80 else "big", r.text[:200])
        assert FAKE_VALUE not in r.text and "fake-input" not in r.text
    assert proposal(bot, call).status == "open" and STATE["got"] == []


@requires_pg
def test_an_unstorable_value_is_422_and_does_not_echo_it(bot, probes):
    allow(bot, "test.keyed")
    call, card_hash = open_card(bot, "test.keyed", {"thing_id": "t1"})
    r = approve(bot, call, card_hash, inputs={"key": FAKE_VALUE + "\u0000"})
    assert r.status_code == 422 and FAKE_VALUE not in r.text and STATE["got"] == []


@requires_pg
def test_a_denial_refuses_inputs(bot, probes):
    allow(bot, "test.keyed")
    call, card_hash = open_card(bot, "test.keyed", {"thing_id": "t1"})
    r = approve(bot, call, card_hash, inputs={"key": FAKE_VALUE}, action="deny")
    assert r.status_code == 422 and r.json()["code"] == "inputs_on_denial" and FAKE_VALUE not in r.text
    assert proposal(bot, call).status == "open"


# ---------------------------------------------------------------------------------------------- the other channels


@requires_pg
def test_mcp_approvals_decide_takes_no_inputs_and_a_card_with_inputs_is_approve_in_studio(bot, probes):
    allow(bot, "test.keyed")
    key, _, own = key_run(bot, "mcp", "manage", "approvals:own")
    call, card_hash = open_card(bot, "test.keyed", {"thing_id": "t1"}, run_id=own)
    text, is_error = raw_mcp_call(bot, key, {
        "run_id": own, "kind": "tool", "key": call, "decision": "approve", "card_hash": card_hash,
        "inputs": {"key": FAKE_VALUE}})
    assert is_error and FAKE_VALUE not in text and "inputs_not_accepted" in text, text  # refused, and not repeated
    bare = mcp_decide(bot, key, call, card_hash, own)
    assert bare.is_error and bare.error["code"] == "approve_in_studio", bare.data
    assert "approvals?approval=" in bare.error["message"]
    assert proposal(bot, call, own).status == "open" and STATE["got"] == []


def test_ag_ui_resume_refuses_inputs_in_the_payload():
    interrupt = interrupt_id("0" * 8 + "-0000-0000-0000-" + "0" * 12, "tool", "call_1")
    entry = ResumeEntry(interrupt_id=interrupt, status="resolved", payload={"approved": True, "inputs": {"key": FAKE_VALUE}})
    with pytest.raises(AgUiInputError) as refused:
        resume_decisions([entry])
    assert refused.value.status_code == 422 and refused.value.code == "resume_payload_invalid"
    assert FAKE_VALUE not in str(refused.value.detail) and refused.value.detail[0]["loc"] == ["body", "resume", 0, "payload", "inputs"]
    plain = ResumeEntry(interrupt_id=interrupt, status="resolved", payload={"approved": True, "card_hash": "ab" * 32})
    assert resume_decisions([plain])[0].card_hash == "ab" * 32


@requires_pg
def test_the_executor_refuses_a_card_with_inputs_from_a_caller_that_cannot_draw_them(bot, probes):
    """What AG-UI `resume[]` and MCP are: `inputs_accepted` is False, so a card with fields is never approved bare."""
    from types import SimpleNamespace

    from eap_api.services.errors import Forbidden  # noqa: F401

    allow(bot, "test.keyed")
    call, card_hash = open_card(bot, "test.keyed", {"thing_id": "t1"})
    access = SimpleNamespace(principal=bot.world.app.state and None)
    from eap_iam import Principal, SignInDeclaration

    person = Principal(tenant_id=bot.tenant, kind="user", subject="alice", provider="x", sign_in=SignInDeclaration(interactive=True))
    access = SimpleNamespace(principal=person)
    from eap_run_store.definition_errors import DefinitionError

    with pytest.raises(DefinitionError) as refused:
        executor(bot).check(bot.tenant, access, bot.run_id, call, card_hash, "alice", inputs=InputValues({"key": FAKE_VALUE}))  # type: ignore[arg-type]
    assert refused.value.status_code == 409 and refused.value.code == "approve_in_studio"
    assert FAKE_VALUE not in str(refused.value.body)
