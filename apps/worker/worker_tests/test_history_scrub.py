"""Scrub on forget (eap_worker.history_scrub): after a person's memory is forgotten, its text is gone from the DBOS
history of the affected runs too. Asserted on the real DBOS tables."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text

from eap_run_store import MemoryStore
from eap_worker import history_scrub, history_steps, workflow_payloads
from worker_tests.history_helpers import dbos_engine, history, holding, set_status, sql
from worker_tests.test_semantic_recall import recall_spec, rturn
from worker_tests.test_shared_memory_run import call, make_store, spec_with
from worker_tests.test_working_memory import conversation


@pytest.fixture
def forget_tenant(worker, tenant):
    yield tenant
    with worker.engine.begin() as conn:
        conn.execute(text("DELETE FROM working_memories WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM workflow_history_scrubs WHERE tenant_id = :t"), {"t": tenant})


def pending(engine, tenant: str) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(
            text("SELECT run_id, scope, attempts, last_error_code FROM workflow_history_scrubs WHERE tenant_id = :t"
                 " ORDER BY id"), {"t": tenant}).mappings()]


def scrub(worker, tenant: str) -> dict:
    """One pass, with the tenant's rows overdue: a test database's clock (a VM's) can step back a little, and a row
    recorded "now" would then not be due yet."""
    with worker.engine.begin() as conn:
        conn.execute(text("UPDATE workflow_history_scrubs SET next_attempt_at = now() - interval '1 minute'"
                          " WHERE tenant_id = :t"), {"t": tenant})
    return asyncio.run(history_scrub.scrub_pending(worker.engine, workflow_payloads.from_runtime()))


def two_conversations(worker, client, worker_settings, tenant, secret: str):
    """Turn A states a fact; turn B, in another conversation of the same person, recalls it. B's model echoes its own
    input only, so B holds the fact in its history purely as memory."""
    agent = uuid.uuid4()
    a = conversation(worker, tenant, agent)
    run_a, row = rturn(worker, client, worker_settings, tenant, a, f"my codeword is {secret}", recall_spec(model="echo"))
    assert row["status"] == "completed"
    b = conversation(worker, tenant, agent)
    run_b, row = rturn(worker, client, worker_settings, tenant, b, "what is my codeword?", recall_spec(model="echo"))
    assert row["status"] == "completed", row
    return a, str(run_a), b, str(run_b)


def test_forget_removes_the_recalled_text_from_the_history_and_keeps_the_turns_own_text(
    worker, client, worker_settings, forget_tenant
):
    schema, tenant = worker_settings.dbos_system_schema, forget_tenant
    secret = f"zanzibar{uuid.uuid4().hex[:8]}"
    _, run_a, _, run_b = two_conversations(worker, client, worker_settings, tenant, secret)
    assert ("operation_outputs", "eap.memory_recall") in holding(schema, run_b, secret)

    MemoryStore(worker.engine).forget_resource(tenant, "user-1")
    counts = scrub(worker, tenant)

    assert counts["scrubbed"] >= 2 and not counts.get("failed")
    assert holding(schema, run_b, secret) == set()
    left = holding(schema, run_a, secret)
    assert left and not [s for _, s in left if s and history_steps.carries_memory(s)], left  # A's own turn text
    assert pending(worker.engine, tenant) == []

    # Idempotent: nothing pending, and scrubbing the same run again changes nothing.
    before = history(schema, run_b)
    assert workflow_payloads.from_runtime().scrub(run_b, "memory") == workflow_payloads.SCRUBBED
    assert history(schema, run_b) == before

    # Every function name a real run records is one the classification knows.
    names = {step for _, step, _ in history(schema, run_a) + history(schema, run_b) if step}
    unknown = {n for n in names if not history_steps.is_classified(n)}
    assert not unknown, unknown

    # DBOS still reads what is left.
    steps = client.list_workflow_steps(run_b)
    recall = next(s for s in steps if s["function_name"] == "eap.memory_recall")
    assert recall["output"] == workflow_payloads.PLACEHOLDER
    [status] = client.list_workflows(workflow_ids=[run_b])
    assert status.status == "SUCCESS"


def test_deleting_the_conversations_scrubs_the_whole_history(worker, client, worker_settings, forget_tenant):
    schema, tenant = worker_settings.dbos_system_schema, forget_tenant
    secret = f"zanzibar{uuid.uuid4().hex[:8]}"
    _, run_a, _, run_b = two_conversations(worker, client, worker_settings, tenant, secret)
    assert "workflow_input" in {table for table, _ in holding(schema, run_a, secret)}

    MemoryStore(worker.engine).forget_resource(tenant, "user-1", include_conversations=True)
    counts = scrub(worker, tenant)

    assert not counts.get("failed") and pending(worker.engine, tenant) == []
    assert holding(schema, run_a, secret) == set() and holding(schema, run_b, secret) == set()

    # The workflow rows stay (a repeated hand-off still attaches to them), and DBOS reads them.
    [status] = client.list_workflows(workflow_ids=[run_a])
    assert status.status == "SUCCESS" and status.input["args"] == ()
    assert client.list_workflow_steps(run_a)
    assert client.retrieve_workflow(run_a).get_result() == workflow_payloads.PLACEHOLDER


def test_an_unfinished_workflow_is_never_scrubbed_and_is_retried(worker, client, worker_settings, forget_tenant):
    schema, tenant = worker_settings.dbos_system_schema, forget_tenant
    secret = f"zanzibar{uuid.uuid4().hex[:8]}"
    _, run_a, _, run_b = two_conversations(worker, client, worker_settings, tenant, secret)
    MemoryStore(worker.engine).forget_resource(tenant, "user-1")
    # B's post-turn work is still going (the run row is final long before the workflow is).
    set_status(schema, run_b, "PENDING")
    try:
        before = history(schema, run_b)
        counts = scrub(worker, tenant)
        assert counts["active"] == 1
        assert history(schema, run_b) == before
        assert [(r["run_id"], r["attempts"], r["last_error_code"]) for r in pending(worker.engine, tenant)] == [
            (run_b, 1, "workflow_active")
        ]
    finally:
        set_status(schema, run_b, "SUCCESS")

    scrub(worker, tenant)

    assert holding(schema, run_b, secret) == set() and pending(worker.engine, tenant) == []


def test_a_derived_workflow_still_running_holds_the_run_back(worker, client, worker_settings, forget_tenant):
    schema, tenant = worker_settings.dbos_system_schema, forget_tenant
    secret = f"zanzibar{uuid.uuid4().hex[:8]}"
    _, _, _, run_b = two_conversations(worker, client, worker_settings, tenant, secret)
    observer = f"{run_b}:memory-observe"
    sql(
        f"INSERT INTO {schema}.workflow_status (workflow_uuid, status, name, created_at, updated_at, priority)"
        " VALUES (:w, 'ENQUEUED', 'eap.memory_observe_run', 0, 0, 0)",
        w=observer,
    )
    try:
        assert workflow_payloads.from_runtime().scrub(run_b, "memory") == workflow_payloads.ACTIVE
        assert holding(schema, run_b, secret)
    finally:
        sql(f"DELETE FROM {schema}.workflow_status WHERE workflow_uuid = :w", w=observer)


def test_the_option_off_scrubs_nothing(worker, client, worker_settings, forget_tenant, monkeypatch):
    schema, tenant = worker_settings.dbos_system_schema, forget_tenant
    secret = f"zanzibar{uuid.uuid4().hex[:8]}"
    _, _, _, run_b = two_conversations(worker, client, worker_settings, tenant, secret)
    MemoryStore(worker.engine).forget_resource(tenant, "user-1")
    monkeypatch.setenv("EAP_FORGET_SCRUBS_WORKFLOW_HISTORY", "0")
    before = history(schema, run_b)

    counts = scrub(worker, tenant)

    assert counts["discarded"] >= 2
    assert history(schema, run_b) == before and pending(worker.engine, tenant) == []


def test_a_failing_scrub_keeps_the_row_and_logs_no_text(worker, forget_tenant, caplog):
    tenant = forget_tenant
    run_id = str(uuid.uuid4())
    with worker.engine.begin() as conn:
        conn.execute(text("INSERT INTO workflow_history_scrubs (tenant_id, run_id, scope, next_attempt_at)"
                          " VALUES (:t, :r, 'memory', now() - interval '1 minute')"), {"t": tenant, "r": run_id})

    class Broken:
        def derived(self, run_ids):
            return {}

        def scrub(self, run_id, scope, workflow_ids=None):
            raise RuntimeError("secret-looking text from the database")

    counts = asyncio.run(history_scrub.scrub_pending(worker.engine, Broken()))

    assert counts["failed"] >= 1
    [row] = pending(worker.engine, tenant)
    assert (row["attempts"], row["last_error_code"]) == (1, "RuntimeError")
    assert "secret-looking" not in caplog.text


def test_the_scrubs_sql_names_every_payload_table_of_the_installed_dbos(worker, worker_settings):
    """A DBOS upgrade that renames a column, or adds a table, fails here instead of leaving text behind."""
    schema = worker_settings.dbos_system_schema
    engine = dbos_engine()
    try:
        with engine.connect() as conn:
            columns: dict[str, set[str]] = {}
            for table, column in conn.execute(text(
                "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :s"
            ), {"s": schema}):
                columns.setdefault(table, set()).add(column)
    finally:
        engine.dispose()
    for table, used in workflow_payloads.USED_COLUMNS.items():
        assert used <= columns[table], (table, used - columns[table])
    assert set(columns) == set(workflow_payloads.USED_COLUMNS) | workflow_payloads.TABLES_WITHOUT_RUN_TEXT, (
        "DBOS has a table eap_worker.workflow_payloads does not know"
    )
    text_columns = {
        "workflow_status": {"inputs", "output", "error"}, "workflow_input": {"inputs"},
        "workflow_output": {"output", "error"}, "operation_outputs": {"output", "error"},
        "workflow_events": {"value"}, "workflow_events_history": {"value"}, "streams": {"value"},
        "notifications": {"message"},
    }
    for table, payloads in text_columns.items():
        assert payloads <= workflow_payloads.USED_COLUMNS[table]


def test_forget_removes_a_deleted_shared_records_text_from_the_history_of_the_run_that_wrote_it(
    worker, client, worker_settings, forget_tenant
):
    """A record about the person, written by a run outside their conversations: forgetting deletes the record, and the
    writer's history is scrubbed of its text."""
    schema, tenant = worker_settings.dbos_system_schema, forget_tenant
    secret = f"zanzibar{uuid.uuid4().hex[:8]}"
    store = make_store(worker, tenant)
    try:
        run_id, _ = call(
            worker, client, tenant, spec_with((store, "read_write")), "remember_shared_memory",
            {"store": "facts", "content": f"the codeword is {secret}", "subject": "user-1"},
        )
        run_id = str(run_id)
        carrying = lambda: {(t, s) for t, s in holding(schema, run_id, secret) if s and history_steps.carries_memory(s)}  # noqa: E731
        assert carrying()

        assert MemoryStore(worker.engine).forget_resource(tenant, "user-1").shared_records == 1
        assert [r["run_id"] for r in pending(worker.engine, tenant)] == [run_id]
        counts = scrub(worker, tenant)

        assert counts["scrubbed"] == 1 and carrying() == set() and pending(worker.engine, tenant) == []
    finally:
        with worker.engine.begin() as conn:
            conn.execute(text("DELETE FROM memory_records WHERE tenant_id = :t"), {"t": tenant})
            conn.execute(text("DELETE FROM memory_stores WHERE tenant_id = :t"), {"t": tenant})
