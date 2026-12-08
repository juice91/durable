"""Migration 0066_api_key_memory_stores: from 0065, up, in step with the models, and down again."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema


def _columns(conn) -> set[str]:
    rows = conn.execute(text(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'api_keys'"
    ))
    return {r[0] for r in rows}


@pytest.fixture
def schema_engine():
    base = _base_url()
    schema = f"eap_test_0066_{uuid.uuid4().hex[:8]}"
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
def test_upgrade_adds_a_nullable_allowlist_and_downgrade_removes_it(schema_engine):
    from alembic import command

    from eap_db import alembic_config

    insert = text(
        "INSERT INTO api_keys (id, tenant_id, name, secret_hash, created_by, memory_store_ids)"
        " VALUES (:id, 't1', 'k', :hash, 'u', CAST(:ids AS jsonb))"
    )
    row = {"id": "a" * 24, "hash": "b" * 64}
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0065_workflow_history_scrubs")
        before = _columns(conn)
        assert "memory_store_ids" not in before
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0066_api_key_memory_stores")
    with schema_engine.connect() as conn:
        assert _columns(conn) == before | {"memory_store_ids"}
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")  # the models describe the head
    with schema_engine.connect() as conn:
        assert schema_diff(conn) == []
    with schema_engine.begin() as conn:
        conn.execute(insert, {**row, "ids": None})
        conn.execute(insert, {**row, "id": "c" * 24, "ids": '["s"]'})
    with schema_engine.begin() as conn:
        command.downgrade(alembic_config(conn), "0065_workflow_history_scrubs")
        assert _columns(conn) == before
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")
