"""`OperationProposalStore`: the proposals of operation cards. Tenant-scoped, the first card is kept, one claim wins,
a claim that never finishes reads `outcome_unknown` and is never run again."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from eap_run_store import NewProposal, OperationProposalStore
from eap_schemas.operations import LEASE_SECONDS

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


@pytest.fixture
def store(engine) -> OperationProposalStore:
    return OperationProposalStore(engine)


@pytest.fixture
def tenant():
    return f"t_{uuid4().hex[:10]}"


def new(tenant: str, **over) -> NewProposal:
    base = dict(
        tenant_id=tenant, run_id=f"run-{uuid4().hex[:8]}", tool_call_id=f"call-{uuid4().hex[:8]}",
        conversation_id="conv-1", agent_id="agent-1", acts_for="person:alice", operation="agent.publish",
        args={"agent_id": "a"}, args_hash="h" * 64, subject_hash="s" * 64,
        card={"title": "Publish agent"}, card_hash="c" * 64, summary="Publish agent", tier=2,
        status="open", code=None, message=None, created_at=NOW, expires_at=NOW + 24 * HOUR,
    )
    base.update(over)
    return NewProposal(**base)


def claimed(store, engine, proposal, approver="person:bob", at=NOW) -> None:
    with Session(engine) as session, session.begin():
        assert store.claim(session, proposal.tenant_id, proposal.run_id, proposal.tool_call_id, approver, at) is True


def test_record_keeps_the_first_row(store, tenant):
    first = new(tenant)
    stored = store.record(first)
    again = store.record(new(
        tenant, run_id=first.run_id, tool_call_id=first.tool_call_id, card={"title": "Another card"},
        card_hash="d" * 64, summary="changed",
    ))
    assert again.id == stored.id
    assert again.card == {"title": "Publish agent"} and again.card_hash == "c" * 64 and again.summary == "Publish agent"
    assert stored.status == "open" and stored.created_at == NOW and stored.claimed_at is None


def test_get_is_tenant_scoped(store, tenant):
    proposal = new(tenant)
    store.record(proposal)
    assert store.get(tenant, proposal.run_id, proposal.tool_call_id) is not None
    assert store.get(f"other_{tenant}", proposal.run_id, proposal.tool_call_id) is None
    assert store.get(tenant, proposal.run_id, "no-such-call") is None
    assert store.get_many(f"other_{tenant}", [(proposal.run_id, proposal.tool_call_id)]) == {}


def test_two_tenants_may_use_the_same_run_and_call_ids(store, tenant):
    one = new(tenant, run_id="run-x", tool_call_id="call-x", card={"title": "one"})
    two = new(f"other_{tenant}", run_id="run-x", tool_call_id="call-x", card={"title": "two"})
    store.record(one), store.record(two)
    assert store.get(tenant, "run-x", "call-x").card == {"title": "one"}
    assert store.get(f"other_{tenant}", "run-x", "call-x").card == {"title": "two"}


def test_claim_succeeds_once(store, engine, tenant):
    proposal = new(tenant)
    store.record(proposal)
    claimed(store, engine, proposal)
    with Session(engine) as session, session.begin():
        assert store.claim(session, tenant, proposal.run_id, proposal.tool_call_id, "person:carol", NOW) is False
    row = store.get(tenant, proposal.run_id, proposal.tool_call_id)
    assert (row.status, row.approver, row.claimed_at) == ("claimed", "person:bob", NOW)
    assert row.lease_until == NOW + timedelta(seconds=LEASE_SECONDS)


def test_claim_is_tenant_scoped_and_refuses_an_expired_card(store, engine, tenant):
    proposal = new(tenant)
    store.record(proposal)
    with Session(engine) as session, session.begin():
        assert store.claim(session, f"other_{tenant}", proposal.run_id, proposal.tool_call_id, "person:bob", NOW) is False
        assert store.claim(
            session, tenant, proposal.run_id, proposal.tool_call_id, "person:bob", proposal.expires_at
        ) is False
    assert store.get(tenant, proposal.run_id, proposal.tool_call_id).status == "open"


def test_a_rolled_back_claim_leaves_the_proposal_open(store, engine, tenant):
    proposal = new(tenant)
    store.record(proposal)
    with Session(engine) as session:
        assert store.claim(session, tenant, proposal.run_id, proposal.tool_call_id, "person:bob", NOW) is True
        session.rollback()
    assert store.get(tenant, proposal.run_id, proposal.tool_call_id).status == "open"


def test_close_marks_an_open_proposal_denied_or_stale_and_nothing_else(store, engine, tenant):
    denied, stale, taken = new(tenant), new(tenant), new(tenant)
    for p in (denied, stale, taken):
        store.record(p)
    claimed(store, engine, taken)
    with Session(engine) as session, session.begin():
        store.close(session, tenant, denied.run_id, denied.tool_call_id, "denied", "The user denied this.", NOW)
        store.close(session, tenant, stale.run_id, stale.tool_call_id, "stale", "The agent changed.", NOW)
        store.close(session, tenant, taken.run_id, taken.tool_call_id, "denied", "late", NOW)
    assert store.get(tenant, denied.run_id, denied.tool_call_id).status == "denied"
    row = store.get(tenant, stale.run_id, stale.tool_call_id)
    assert (row.status, row.message, row.finished_at) == ("stale", "The agent changed.", NOW)
    assert store.get(tenant, taken.run_id, taken.tool_call_id).status == "claimed"


def test_finish_only_from_claimed(store, engine, tenant):
    open_one, taken = new(tenant), new(tenant)
    store.record(open_one), store.record(taken)
    claimed(store, engine, taken)
    assert store.finish(tenant, open_one.run_id, open_one.tool_call_id, "succeeded", None, "done", {}, NOW) is False
    assert store.get(tenant, open_one.run_id, open_one.tool_call_id).status == "open"
    ids = {"agent_id": "a", "version": 4}
    assert store.finish(tenant, taken.run_id, taken.tool_call_id, "succeeded", "published", "Published.", ids, NOW) is True
    assert store.finish(tenant, taken.run_id, taken.tool_call_id, "failed", "x", "again", {}, NOW) is False
    row = store.get(tenant, taken.run_id, taken.tool_call_id)
    assert (row.status, row.code, row.message, row.ids, row.finished_at) == ("succeeded", "published", "Published.", ids, NOW)
    result = store.read_result(tenant, taken.run_id, taken.tool_call_id, NOW)
    assert (result.status, result.code, result.ids) == ("succeeded", "published", ids)


def test_a_failed_execution_reads_failed_with_its_code(store, engine, tenant):
    proposal = new(tenant)
    store.record(proposal)
    claimed(store, engine, proposal)
    store.finish(tenant, proposal.run_id, proposal.tool_call_id, "failed", "runs_active", "The workflow has runs.", {}, NOW)
    result = store.read_result(tenant, proposal.run_id, proposal.tool_call_id, NOW)
    assert (result.status, result.code, result.message) == ("failed", "runs_active", "The workflow has runs.")


def test_inside_the_lease_reads_pending(store, engine, tenant):
    proposal = new(tenant)
    store.record(proposal)
    claimed(store, engine, proposal)
    result = store.read_result(tenant, proposal.run_id, proposal.tool_call_id, NOW + timedelta(seconds=LEASE_SECONDS - 1))
    assert result.status == "pending"
    assert store.get(tenant, proposal.run_id, proposal.tool_call_id).status == "claimed"


def test_a_claimed_proposal_past_its_lease_reads_outcome_unknown_and_stays_so(store, engine, tenant):
    proposal = new(tenant)
    store.record(proposal)
    claimed(store, engine, proposal)
    late = NOW + timedelta(seconds=LEASE_SECONDS + 1)
    first = store.read_result(tenant, proposal.run_id, proposal.tool_call_id, late)
    assert first.status == "outcome_unknown" and first.code == "outcome_unknown"
    assert "current state" in first.message
    assert store.get(tenant, proposal.run_id, proposal.tool_call_id).status == "unknown"
    # A finish that arrives after the lease changes nothing, and neither does a second read.
    assert store.finish(tenant, proposal.run_id, proposal.tool_call_id, "succeeded", None, "late", {}, late) is False
    assert store.read_result(tenant, proposal.run_id, proposal.tool_call_id, late).status == "outcome_unknown"
    with Session(engine) as session, session.begin():
        assert store.claim(session, tenant, proposal.run_id, proposal.tool_call_id, "person:carol", late) is False


def test_open_counts_ignore_expired_and_decided(store, engine, tenant):
    mine = [new(tenant, run_id="run-a") for _ in range(2)]
    other_run_same_conversation = new(tenant, run_id="run-b")
    other_conversation = new(tenant, run_id="run-a", conversation_id="conv-2")
    expired = new(tenant, run_id="run-a", expires_at=NOW - timedelta(seconds=1))
    decided = new(tenant, run_id="run-a")
    refused = new(tenant, run_id="run-a", status="refused", code="invalid_arguments", message="Bad.", card=None,
                  card_hash=None, summary=None, subject_hash=None)
    for p in (*mine, other_run_same_conversation, other_conversation, expired, decided, refused):
        store.record(p)
    with Session(engine) as session, session.begin():
        store.close(session, tenant, decided.run_id, decided.tool_call_id, "denied", "no", NOW)
    counts = store.open_counts(tenant, "run-a", "conv-1", NOW)
    assert counts.open_in_conversation == 3  # two of mine and the one of run-b
    assert counts.in_run == 6  # every row of the run: open (two conversations), expired, decided, refused
    other = store.open_counts(f"other_{tenant}", "run-a", "conv-1", NOW)
    assert (other.open_in_conversation, other.in_run) == (0, 0)
    assert store.open_counts(tenant, "run-a", None, NOW).open_in_conversation == 0


def test_denied_before_is_keyed_by_conversation_and_args_hash(store, engine, tenant):
    proposal = new(tenant, conversation_id="conv-1", args_hash="a" * 64)
    store.record(proposal)
    assert store.denied_before(tenant, "conv-1", "agent.publish", "a" * 64) is False
    with Session(engine) as session, session.begin():
        store.close(session, tenant, proposal.run_id, proposal.tool_call_id, "denied", "no", NOW)
    assert store.denied_before(tenant, "conv-1", "agent.publish", "a" * 64) is True
    assert store.denied_before(tenant, "conv-2", "agent.publish", "a" * 64) is False
    assert store.denied_before(tenant, "conv-1", "agent.publish", "b" * 64) is False
    assert store.denied_before(tenant, "conv-1", "run.cancel", "a" * 64) is False
    assert store.denied_before(f"other_{tenant}", "conv-1", "agent.publish", "a" * 64) is False
    assert store.denied_before(tenant, None, "agent.publish", "a" * 64) is False


def test_refused_row_reads_its_code(store, tenant):
    proposal = new(
        tenant, status="refused", code="not_found", message="No such agent.", card=None, card_hash=None,
        summary=None, subject_hash=None,
    )
    stored = store.record(proposal)
    assert stored.status == "refused" and stored.finished_at == NOW
    result = store.read_result(tenant, proposal.run_id, proposal.tool_call_id, NOW)
    assert (result.status, result.code, result.message) == ("refused", "not_found", "No such agent.")


def test_results_of_the_other_states(store, engine, tenant):
    waiting, expired, denied, stale = new(tenant), new(tenant, expires_at=NOW - HOUR), new(tenant), new(tenant)
    for p in (waiting, expired, denied, stale):
        store.record(p)
    with Session(engine) as session, session.begin():
        store.close(session, tenant, denied.run_id, denied.tool_call_id, "denied", "The user denied this.", NOW)
        store.close(session, tenant, stale.run_id, stale.tool_call_id, "stale", "The draft changed.", NOW)
    read = lambda p: store.read_result(tenant, p.run_id, p.tool_call_id, NOW)  # noqa: E731
    assert (read(waiting).status, read(waiting).code) == ("pending", "awaiting_approval")
    assert (read(expired).status, read(expired).code) == ("refused", "expired")
    assert (read(denied).status, read(denied).code) == ("refused", "denied")
    assert (read(stale).status, read(stale).code, read(stale).message) == ("refused", "changed_since_card", "The draft changed.")
    assert store.read_result(tenant, "run-none", "call-none", NOW).code == "not_found"
    assert store.read_result(f"other_{tenant}", denied.run_id, denied.tool_call_id, NOW).code == "not_found"


def test_get_many_returns_the_keys_asked_for(store, tenant):
    a, b, c = new(tenant), new(tenant), new(tenant)
    for p in (a, b, c):
        store.record(p)
    found = store.get_many(tenant, [(a.run_id, a.tool_call_id), (c.run_id, c.tool_call_id), ("no", "no")])
    assert set(found) == {(a.run_id, a.tool_call_id), (c.run_id, c.tool_call_id)}
    assert store.get_many(tenant, []) == {}


def test_the_row_never_holds_more_than_it_was_given(store, engine, tenant):
    proposal = new(tenant)
    store.record(proposal)
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT args, card, approver, ids FROM operation_proposals WHERE tenant_id = :t AND run_id = :r"
        ), {"t": tenant, "r": proposal.run_id}).one()
    assert row.args == {"agent_id": "a"} and row.card == {"title": "Publish agent"}
    assert row.approver is None and row.ids is None
