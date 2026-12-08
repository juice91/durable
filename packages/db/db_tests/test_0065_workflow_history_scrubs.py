"""Migration 0065_workflow_history_scrubs: from 0064, up, in step with the models, its scope check, and down again."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

NEW = "workflow_history_scrubs"


def _tables(conn) -> set[str]:
    rows = conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"))
    return {r[0] for r in rows}


@pytest.fixture
def schema_engine():
    base = _base_url()
    schema = f"eap_test_0065_{uuid.uuid4().hex[:8]}"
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
def test_upgrade_adds_the_table_with_its_scope_check_and_downgrade_removes_only_it(schema_engine):
    from alembic import command

    from eap_db import alembic_config

    insert = text("INSERT INTO workflow_history_scrubs (tenant_id, run_id, scope) VALUES ('t1', 'r1', :s)")
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0064_shared_memory")
        before = _tables(conn)
        assert NEW not in before
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0065_workflow_history_scrubs")
    with schema_engine.connect() as conn:
        assert _tables(conn) == before | {NEW}
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")  # the models describe the head
    with schema_engine.connect() as conn:
        assert schema_diff(conn) == []
    with schema_engine.begin() as conn:
        for scope in ("memory", "all"):
            conn.execute(insert, {"s": scope})
        assert conn.execute(text("SELECT sum(attempts) FROM workflow_history_scrubs")).scalar_one() == 0
    with pytest.raises(IntegrityError):
        with schema_engine.begin() as conn:
            conn.execute(insert, {"s": "other"})
    with schema_engine.begin() as conn:
        command.downgrade(alembic_config(conn), "0064_shared_memory")
        assert _tables(conn) == before
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")
