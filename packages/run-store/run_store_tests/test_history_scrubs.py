"""The pending scrubs of workflow history (0065_workflow_history_scrubs): forget and conversation deletion record them
in their own transaction, and the worker's claim, defer and finish."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text

from eap_run_store import RecordWriter, ResourceBusy, SharedMemoryStore
from eap_run_store import memory as memory_module
from eap_run_store.history_scrubs import ALL, MEMORY, HistoryScrubStore
from run_store_tests.test_memory_store import (  # noqa: F401 - fixtures
    _cleanup,
    add_turn,
    agent,
    conversation,
    pytestmark,
    run_of,
    runs,
    store,
    tenant,
)


def pending(engine, tenant: str) -> list[tuple[str, str]]:
    with engine.connect() as conn:
        return sorted(
            (r.run_id, r.scope)
            for r in conn.execute(
                text("SELECT run_id, scope FROM workflow_history_scrubs WHERE tenant_id = :t"), {"t": tenant}
            )
        )


@pytest.fixture(autouse=True)
def _scrubs(engine, tenant):
    yield
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM workflow_history_scrubs WHERE tenant_id LIKE :t"), {"t": tenant + "%"})


def test_forget_records_a_memory_scrub_per_run_of_the_resources_conversations(store, runs, engine, tenant, agent):
    mine = conversation(runs, tenant, agent, resource="u1", turns=2)
    other = conversation(runs, tenant, agent, resource="u2", turns=1)
    expected = sorted((str(run_of(engine, tenant, mine, n)), MEMORY) for n in (1, 2))

    store.forget_resource(tenant, "u1")

    assert pending(engine, tenant) == expected
    assert str(run_of(engine, tenant, other, 1)) not in {r for r, _ in pending(engine, tenant)}


def test_forgetting_the_conversations_too_records_the_whole_history(store, runs, engine, tenant, agent):
    conv = conversation(runs, tenant, agent, resource="u1", turns=1)
    run = str(run_of(engine, tenant, conv, 1))

    store.forget_resource(tenant, "u1", include_conversations=True)

    assert pending(engine, tenant) == [(run, ALL), (run, MEMORY)]


def test_deleting_a_conversation_records_the_whole_history_of_its_runs(store, runs, engine, tenant, agent):
    conv = conversation(runs, tenant, agent, resource=None, turns=2)
    expected = sorted((str(run_of(engine, tenant, conv, n)), ALL) for n in (1, 2))

    assert store.delete_conversation(tenant, conv)

    assert pending(engine, tenant) == expected


def test_a_rolled_back_forget_records_nothing(store, runs, engine, tenant, agent, monkeypatch):
    conv = conversation(runs, tenant, agent, resource="u1", turns=1)

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(memory_module, "_scrub_runs", boom)  # fails after the scrubs were recorded
    with pytest.raises(RuntimeError, match="boom"):
        store.forget_resource(tenant, "u1")
    with pytest.raises(RuntimeError, match="boom"):
        store.delete_conversation(tenant, conv)

    assert pending(engine, tenant) == []


def test_a_refused_forget_records_nothing(store, runs, engine, tenant, agent):
    conv = conversation(runs, tenant, agent, resource="u1")
    add_turn(engine, tenant, agent, conv, 1, status="running")

    with pytest.raises(ResourceBusy):
        store.forget_resource(tenant, "u1")

    assert pending(engine, tenant) == []


def test_claim_leases_defer_backs_off_and_finish_removes(store, runs, engine, tenant, agent):
    conv = conversation(runs, tenant, agent, resource="u1", turns=1)
    store.forget_resource(tenant, "u1")
    scrubs = HistoryScrubStore(engine)
    with engine.begin() as conn:  # overdue: a VM database clock can step back past "now"
        conn.execute(text("UPDATE workflow_history_scrubs SET next_attempt_at = now() - interval '1 minute'"
                          " WHERE tenant_id = :t"), {"t": tenant})

    def mine(rows):
        return [r for r in rows if r.tenant_id == tenant]

    [row] = mine(scrubs.claim(1000, timedelta(minutes=5)))
    assert (row.run_id, row.scope, row.attempts) == (str(run_of(engine, tenant, conv, 1)), MEMORY, 0)
    assert mine(scrubs.claim(1000, timedelta(minutes=5))) == []  # leased

    scrubs.defer(row.id, "workflow_active", timedelta(minutes=-1))  # due again at once
    [again] = mine(scrubs.claim(1000, timedelta(0)))
    assert again.attempts == 1

    scrubs.finish([again.id])
    assert pending(engine, tenant) == []


def test_unfinished_runs_names_only_the_runs_still_under_way(engine, runs, tenant, agent):
    conv = conversation(runs, tenant, agent, resource="u1", turns=1)
    done = str(run_of(engine, tenant, conv, 1))
    live_conv = conversation(runs, tenant, agent, resource="u1")
    live = str(add_turn(engine, tenant, agent, live_conv, 1, status="queued"))

    found = HistoryScrubStore(engine).unfinished_runs([done, live, str(uuid.uuid4()), "sched-eap.x-1"])

    assert found == {live}


# ------------------------------------------------------------------------- shared memory records (0064)


@pytest.fixture
def shared(engine, tenant):
    """A shared memory store of the tenant, and `write(content, run_id, **record)` into it."""
    memory = SharedMemoryStore(engine)
    sid = memory.create(tenant, name="facts", embedding_model="test:hash768", dimensions=768)["id"]

    def write(content: str, run_id: str | None, agent: str, **record):
        return memory.remember(
            tenant, sid, content=content, embedding=[0.1] * 768, embedding_model="test:hash768",
            writer=RecordWriter("agent", agent), idempotency_key=uuid.uuid4().hex, run_id=run_id, **record,
        )

    yield write
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM memory_records WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM memory_stores WHERE tenant_id = :t"), {"t": tenant})


def records(engine, tenant: str) -> int:
    with engine.connect() as conn:
        return conn.execute(text("SELECT count(*) FROM memory_records WHERE tenant_id = :t"), {"t": tenant}).scalar_one()


def test_forget_also_scrubs_the_runs_that_wrote_the_deleted_shared_records(store, runs, engine, tenant, agent, shared):
    mine = conversation(runs, tenant, agent, resource="u1", turns=1)
    other = conversation(runs, tenant, agent, resource="u2", turns=2)
    own, wrote_about, unrelated = (
        str(run_of(engine, tenant, mine, 1)), str(run_of(engine, tenant, other, 1)),
        str(run_of(engine, tenant, other, 2)),
    )
    shared("from u1", own, agent)
    shared("about u1", wrote_about, agent, subject="u1")  # another person's turn wrote it
    shared("about u1, by a person", None, agent, subject="u1")  # no run, so no history
    shared("about u2", unrelated, agent, subject="u2")

    assert store.forget_resource(tenant, "u1").shared_records == 3

    assert pending(engine, tenant) == sorted([(own, MEMORY), (wrote_about, MEMORY)])
    assert records(engine, tenant) == 1


def test_a_rolled_back_forget_keeps_the_shared_records_and_records_nothing(
    store, runs, engine, tenant, agent, shared, monkeypatch
):
    conv = conversation(runs, tenant, agent, resource="u2", turns=1)
    shared("about u1", str(run_of(engine, tenant, conv, 1)), agent, subject="u1")

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(memory_module, "_scrub_runs", boom)  # fails after the delete and the recording
    with pytest.raises(RuntimeError, match="boom"):
        store.forget_resource(tenant, "u1")

    assert pending(engine, tenant) == [] and records(engine, tenant) == 1
