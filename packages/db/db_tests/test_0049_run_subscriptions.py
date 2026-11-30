"""Migration 0049_run_subscriptions: over a database with runs, down and up again, and in step with the models."""

from __future__ import annotations

import uuid

from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

TABLES = {"run_subscriptions", "run_subscription_deliveries"}


def _tables(conn) -> set[str]:
    rows = conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"))
    return {r[0] for r in rows}


@requires_schema
def test_upgrade_keeps_runs_and_downgrade_removes_only_the_new_objects():
    from alembic import command

    from eap_db import alembic_config

    base = _base_url()
    schema = f"eap_test_0049_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    admin.dispose()
    engine = create_engine(schema_url(base, schema))
    try:
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0048_subscription_source_index")
            assert not TABLES & _tables(conn)
            conn.execute(text(
                "INSERT INTO runs (id, tenant_id, kind, workflow_id, workflow_version, status, input, created_at,"
                " updated_at, finished_at) VALUES ('r1', 't1', 'workflow', 'w1', 1, 'completed', '{}', now(), now(), now())"
            ))
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
        with engine.connect() as conn:
            assert TABLES <= _tables(conn) and schema_diff(conn) == []
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "0048_subscription_source_index")
            assert not TABLES & _tables(conn)
            assert conn.execute(text("SELECT count(*) FROM runs")).scalar_one() == 1
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
    finally:
        engine.dispose()
        drop_schema(base, schema)
