"""The inputs of an operation card (design: "Studio operations as cards", 4.4 rule 7 and 4.6): what the approver sends
must be what the card asks for, a typed name must be the target's, and a value reaches `execute` once and nowhere else.
The entries are the probes of `operation_probes.py`."""

from __future__ import annotations

import pytest

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .operation_probes import FAKE_VALUE, STATE, allow, probes  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import cleanup  # noqa: F401 - fixtures
from .test_operation_approval import audit, decision_event, open_card, proposal, result_for_the_run
from .test_operations_assess import bot, clean_proposals  # noqa: F401 - fixtures
from .test_tier3_person import approve

pytestmark = requires_pg


def keyed(bot, thing: str = "t1"):
    allow(bot, "test.keyed", "test.destroy", "test.echo")
    return open_card(bot, "test.keyed", {"thing_id": thing})


def refused_with(r, status: int, code: str):
    assert r.status_code == status and r.json()["code"] == code, r.text
    assert FAKE_VALUE not in r.text


def nothing_happened(bot, call: str):
    assert proposal(bot, call).status == "open" and decision_event(bot, call) is None
    assert STATE["got"] == [] and bot.world.fake.sent == []


# --------------------------------------------------------------------------------------------------- confirm_name


@pytest.mark.parametrize("typed", ["T1", "t 1", " t1x", "‮t1", "t1‮", "T-1"])
def test_confirm_name_must_match_the_target_name(bot, probes, typed):
    allow(bot, "test.destroy")
    call, card_hash = open_card(bot, "test.destroy", {"thing_id": "t1"})
    refused_with(approve(bot, call, card_hash, inputs={"confirm": typed}), 422, "input_invalid")
    nothing_happened(bot, call)


def test_confirm_name_is_compared_after_unicode_normalisation_and_trimming(bot, probes):
    allow(bot, "test.destroy")
    call, card_hash = open_card(bot, "test.destroy", {"thing_id": "Café"})  # composed
    r = approve(bot, call, card_hash, inputs={"confirm": "  Cafe\u0301 "})  # decomposed, padded
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert len(STATE["got"]) == 1 and STATE["got"][0]["confirm"] == "  Cafe\u0301 "  # what was typed, as typed


def test_a_missing_confirm_name_is_input_required(bot, probes):
    allow(bot, "test.destroy")
    call, card_hash = open_card(bot, "test.destroy", {"thing_id": "t1"})
    r = approve(bot, call, card_hash, inputs={})
    refused_with(r, 422, "input_required")
    assert r.json()["field"] == "confirm"
    refused_with(approve(bot, call, card_hash), 422, "input_required")  # no `inputs` at all
    nothing_happened(bot, call)


# ------------------------------------------------------------------------------------------------- the other kinds


def test_required_unknown_and_malformed_inputs(bot, probes):
    call, card_hash = keyed(bot)
    refused_with(approve(bot, call, card_hash, inputs={}), 422, "input_required")
    refused_with(approve(bot, call, card_hash, inputs={"key": FAKE_VALUE, "other": "x"}), 422, "input_unknown")
    refused_with(approve(bot, call, card_hash, inputs={"key": FAKE_VALUE, "note": "n" * 21}), 422, "input_invalid")
    refused_with(approve(bot, call, card_hash, inputs={"key": FAKE_VALUE, "color": "blue"}), 422, "input_invalid")
    refused_with(approve(bot, call, card_hash, inputs={"key": FAKE_VALUE, "pick": "no-such-secret"}), 422, "input_invalid")
    refused_with(approve(bot, call, card_hash, inputs={"key": FAKE_VALUE, "file": "not-an-attachment"}), 422, "input_invalid")
    nothing_happened(bot, call)


def test_every_kind_passes_and_the_values_reach_execute_once(bot, probes):
    call, card_hash = keyed(bot)
    file_id = next(iter(STATE["files"]))
    sent = {"key": FAKE_VALUE, "note": "hello", "color": "red", "pick": "prod-key", "file": file_id}
    r = approve(bot, call, card_hash, inputs=sent)
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert STATE["got"] == [sent] and len(STATE["executed"]) == 1
    assert FAKE_VALUE not in r.text


def test_an_optional_input_may_be_left_out(bot, probes):
    call, card_hash = keyed(bot)
    assert approve(bot, call, card_hash, inputs={"key": FAKE_VALUE}).status_code == 200
    assert STATE["got"] == [{"key": FAKE_VALUE}]


def test_a_denial_takes_no_inputs_and_needs_none(bot, probes):
    call, card_hash = keyed(bot)
    refused_with(approve(bot, call, card_hash, inputs={"key": FAKE_VALUE}, action="deny"), 422, "inputs_on_denial")
    assert proposal(bot, call).status == "open"
    r = approve(bot, call, card_hash, action="deny")
    assert r.status_code == 200 and r.json()["decision"] == "denied" and proposal(bot, call).status == "denied"


# ------------------------------------------------------------------------------------------------- failure paths


@pytest.mark.parametrize("thing, message", [("fail-1", "the service refused [input]"), ("echo-1", "stored [input] ok")])
def test_a_message_that_echoes_the_value_is_scrubbed_everywhere_it_is_kept(bot, probes, thing, message):
    allow(bot, "test.echo")
    call, card_hash = open_card(bot, "test.echo", {"thing_id": thing})
    r = approve(bot, call, card_hash, inputs={"key": FAKE_VALUE})
    assert r.status_code == 200 and FAKE_VALUE not in r.text, r.text
    assert r.json()["operation"]["message"] == message
    row = proposal(bot, call)
    assert row.message == message and FAKE_VALUE not in str(row)
    assert result_for_the_run(bot, call)["message"] == message
    assert not any(FAKE_VALUE in str(entry) for entry in audit(bot))


def test_an_unexpected_failure_says_nothing_and_keeps_no_value(bot, probes):
    allow(bot, "test.echo")
    call, card_hash = open_card(bot, "test.echo", {"thing_id": "boom-1"})
    r = approve(bot, call, card_hash, inputs={"key": FAKE_VALUE})
    assert r.status_code == 200 and r.json()["operation"]["code"] == "internal_error" and FAKE_VALUE not in r.text
    assert FAKE_VALUE not in str(proposal(bot, call))


def test_a_failed_execution_is_final_and_a_second_approval_does_not_run_it_again(bot, probes):
    allow(bot, "test.echo")
    call, card_hash = open_card(bot, "test.echo", {"thing_id": "fail-2"})
    assert approve(bot, call, card_hash, inputs={"key": FAKE_VALUE}).status_code == 200
    again = approve(bot, call, card_hash, inputs={"key": FAKE_VALUE})
    assert again.status_code == 409 and FAKE_VALUE not in again.text
    assert STATE["got"] == [{"key": FAKE_VALUE}]  # run once; the value was never kept, so a new proposal needs it again
    assert proposal(bot, call).status == "failed"


def test_the_changed_subject_is_refused_before_the_inputs_are_read(bot, probes, monkeypatch):
    call, card_hash = keyed(bot)
    from eap_api.services.operations.registry import OPERATIONS

    monkeypatch.setattr(OPERATIONS.get("test.keyed"), "subject", lambda ctx, args: {"thing_id": "other"}, raising=False)
    r = approve(bot, call, card_hash, inputs={"key": FAKE_VALUE})
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card" and FAKE_VALUE not in r.text
    assert STATE["got"] == [] and proposal(bot, call).status == "stale"
