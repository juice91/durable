"""Migration 0057_connected_accounts: from 0056, up, in step with the models, down again, and up once more."""

from __future__ import annotations

import uuid

from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

TABLES = {"integration_oauth_clients", "integration_apps", "connected_accounts", "app_connections", "oauth_flows"}


def _tables(conn) -> set[str]:
    rows = conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"))
    return {r[0] for r in rows}


@requires_schema
def test_upgrade_adds_the_tables_and_downgrade_removes_only_them():
    from alembic import command

    from eap_db import alembic_config

    base = _base_url()
    schema = f"eap_test_0057_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    admin.dispose()
    engine = create_engine(schema_url(base, schema))
    try:
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0056_restore_quiesce")
            before = _tables(conn)
            assert not TABLES & before
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
        with engine.connect() as conn:
            assert TABLES <= _tables(conn) and schema_diff(conn) == []
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "0056_restore_quiesce")
            assert _tables(conn) == before
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
    finally:
        engine.dispose()
        drop_schema(base, schema)
