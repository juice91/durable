"""Migration 0070_operation_proposals: from 0069, up, in step with the models, and down again."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

TABLE = "operation_proposals"
INDEXES = {
    "ix_operation_proposals_conversation",
    "ix_operation_proposals_run",
    "uq_operation_proposals_call",
    "operation_proposals_pkey",
}


def _columns(conn) -> dict[str, str]:
    rows = conn.execute(text(
        "SELECT column_name, is_nullable FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = :t"
    ), {"t": TABLE}).all()
    return {name: nullable for name, nullable in rows}


def _indexes(conn) -> set[str]:
    return set(conn.execute(text(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = :t"
    ), {"t": TABLE}).scalars())


def _foreign_keys(conn) -> int:
    return conn.execute(text(
        "SELECT count(*) FROM information_schema.table_constraints WHERE table_schema = current_schema() "
        "AND table_name = :t AND constraint_type = 'FOREIGN KEY'"
    ), {"t": TABLE}).scalar_one()


@pytest.fixture
def schema_engine():
    base = _base_url()
    schema = f"eap_test_0070_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    admin.dispose()
    engine = create_engine(schema_url(base, schema))
    try:
        yield engine
    finally:
        engine.dispose()
        drop_schema(base, schema)


@requires_schema
def test_upgrade_creates_the_table_and_downgrade_drops_it_without_touching_another_table(schema_engine):
    from alembic import command

    from eap_db import alembic_config

    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0069_appended_messages")
        assert _columns(conn) == {}
        before = set(conn.execute(text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
        )).scalars())
        runs_before = conn.execute(text(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'runs'"
        )).scalar_one()
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0070_operation_proposals")
        columns = _columns(conn)
        assert set(columns) == {
            "tenant_id", "id", "run_id", "tool_call_id", "conversation_id", "agent_id", "acts_for", "operation",
            "args", "args_hash", "subject_hash", "card", "card_hash", "summary", "tier", "status", "code", "message",
            "ids", "approver", "lease_until", "created_at", "expires_at", "claimed_at", "finished_at",
        }
        assert columns["tenant_id"] == "NO" and columns["status"] == "NO" and columns["card"] == "YES"
        assert INDEXES <= _indexes(conn)
        assert _foreign_keys(conn) == 0
        after = set(conn.execute(text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
        )).scalars())
        assert after - before == {TABLE}
        assert conn.execute(text(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'runs'"
        )).scalar_one() == runs_before
        # The models already carry 0071's eval_case_results.trial, 0072's runs.secret_names and 0073's two columns of
        # settings_connections; nothing else differs.
        later = ("'trial'", "'secret_names'", "'settings_connections'", "kb_documents", "kb_original_blobs")
        assert [d for d in schema_diff(conn) if not any(name in repr(d) for name in later)] == []
    with schema_engine.begin() as conn:
        command.downgrade(alembic_config(conn), "0069_appended_messages")
        assert _columns(conn) == {}

