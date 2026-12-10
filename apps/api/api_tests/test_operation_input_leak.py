"""A typed value is in no table, log, answer or stream (design: "Studio operations as cards", section 5, and AGENTS.md
"Secrets"). A recognisable fake value is approved into the probe entries, by success, by a refusal that echoes it, by an
unexpected failure and by a crash after the claim; afterwards every row of every table, every log line and every read an
approval has is searched for it. The one place it may be is the entry's own memory while `execute` runs."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from eap_run_store import OperationProposalStore
from eap_schemas.operations import LEASE_SECONDS

from eap_api.services.operations.executor import OperationExecutor
from eap_api.services.operations.registry import Outcome

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .operation_probes import FAKE_VALUE, STATE, allow, probes  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import cleanup  # noqa: F401 - fixtures
from .test_operation_approval import open_card, proposal, result_for_the_run
from .test_operations_assess import bot, clean_proposals  # noqa: F401 - fixtures
from .test_tier3_person import approve

pytestmark = requires_pg


def tables_holding(bot, marker: str) -> list[str]:
    """The tables of the test schema with a row that, as JSON, holds `marker` (every column, `card` and `args` included)."""
    names = [r[0] for r in bot.world.sql(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'")]
    return [n for n in names if bot.world.sql(f'SELECT 1 FROM "{n}" t WHERE row_to_json(t)::text LIKE :m LIMIT 1', m=f"%{marker}%")]


def reads(bot, call: str) -> str:
    """Everything a person or a Bot can read about the approval afterwards, as text."""
    out = [str(result_for_the_run(bot, call))]
    with bot.world.rest() as c:
        for status in ("pending", "decided"):
            out.append(c.get(f"/approvals?status={status}", headers=bot.headers).text)
    return "\n".join(out)


def test_the_value_is_in_no_table_log_or_read_after_a_success(bot, probes, caplog):
    caplog.set_level(logging.DEBUG)
    allow(bot, "test.keyed")
    call, card_hash = open_card(bot, "test.keyed", {"thing_id": "t1"})
    sent = {"key": FAKE_VALUE, "note": FAKE_VALUE[:15]}
    r = approve(bot, call, card_hash, inputs=sent)
    assert r.status_code == 200 and STATE["got"] == [sent]  # it did reach the entry
    assert FAKE_VALUE not in r.text and FAKE_VALUE not in reads(bot, call)
    assert tables_holding(bot, FAKE_VALUE) == []
    assert FAKE_VALUE not in caplog.text


def test_the_value_is_in_no_table_log_or_read_after_a_refusal_that_echoes_it(bot, probes, caplog):
    caplog.set_level(logging.DEBUG)
    allow(bot, "test.echo")
    for thing in ("fail-1", "echo-1", "boom-1"):
        call, card_hash = open_card(bot, "test.echo", {"thing_id": thing})
        r = approve(bot, call, card_hash, inputs={"key": FAKE_VALUE})
        assert r.status_code == 200, r.text
        assert FAKE_VALUE not in r.text and FAKE_VALUE not in reads(bot, call), thing
    assert tables_holding(bot, FAKE_VALUE) == []
    assert FAKE_VALUE not in caplog.text


def test_the_value_is_in_no_table_after_a_crash_between_the_claim_and_the_result(bot, probes, monkeypatch):
    allow(bot, "test.keyed")
    call, card_hash = open_card(bot, "test.keyed", {"thing_id": "t1"})

    def crash(self, checked, user_id):
        assert checked.inputs["key"] == FAKE_VALUE  # it was there until the process died
        return Outcome("failed", "crashed", None)

    monkeypatch.setattr(OperationExecutor, "execute", crash)
    assert approve(bot, call, card_hash, inputs={"key": FAKE_VALUE}).status_code == 200
    assert proposal(bot, call).status == "claimed"
    later = datetime.now(timezone.utc) + timedelta(seconds=LEASE_SECONDS + 5)
    unknown = OperationProposalStore(bot.world.app.state.database_engine).read_result(bot.tenant, bot.run_id, call, later)
    assert unknown.status == "outcome_unknown"
    assert tables_holding(bot, FAKE_VALUE) == []


def test_a_replayed_approval_has_no_value_to_replay(bot, probes):
    allow(bot, "test.keyed")
    call, card_hash = open_card(bot, "test.keyed", {"thing_id": "t1"})
    assert approve(bot, call, card_hash, inputs={"key": FAKE_VALUE}).status_code == 200
    again = approve(bot, call, card_hash)  # a retry that carries nothing: refused as decided, nothing is run
    assert again.status_code == 409 and len(STATE["executed"]) == 1
    assert tables_holding(bot, FAKE_VALUE) == []


def test_a_refused_approval_leaves_the_value_nowhere_either(bot, probes, caplog):
    caplog.set_level(logging.DEBUG)
    allow(bot, "test.keyed")
    call, card_hash = open_card(bot, "test.keyed", {"thing_id": "t1"})
    bad = approve(bot, call, "0" * 64, inputs={"key": FAKE_VALUE})  # wrong hash
    unknown = approve(bot, call, card_hash, inputs={"key": FAKE_VALUE, "nope": "x"})
    too_long = approve(bot, call, card_hash, inputs={"key": FAKE_VALUE, "note": FAKE_VALUE})
    for r in (bad, unknown, too_long):
        assert r.status_code in (409, 422) and FAKE_VALUE not in r.text
    assert STATE["got"] == [] and tables_holding(bot, FAKE_VALUE) == [] and FAKE_VALUE not in caplog.text


def test_the_scan_does_find_a_value_that_was_stored(bot, probes):
    """The scan is not vacuous: the same marker written to a row is reported with the table that holds it."""
    allow(bot, "test.keyed")
    open_card(bot, "test.keyed", {"thing_id": "t1"})
    assert tables_holding(bot, FAKE_VALUE) == []
    bot.world.sql("UPDATE operation_proposals SET message = :m WHERE tenant_id = :t", m=f"stored {FAKE_VALUE}", t=bot.tenant)
    assert tables_holding(bot, FAKE_VALUE) == ["operation_proposals"]
