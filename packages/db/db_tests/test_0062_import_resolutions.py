"""Migration 0062_import_resolutions: from 0061, up, in step with the models, down again, and up once more."""

from __future__ import annotations

import uuid

from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

TABLES = {"workflow_import_drafts", "workflow_import_resolutions"}


def _tables(conn) -> set[str]:
    rows = conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"))
    return {r[0] for r in rows}


@requires_schema
def test_upgrade_adds_two_tables_and_downgrade_removes_only_them():
    from alembic import command

    from eap_db import alembic_config

    base = _base_url()
    schema = f"eap_test_0062_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    admin.dispose()
    engine = create_engine(schema_url(base, schema))
    try:
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0061_model_capability_probes")
            before = _tables(conn)
            assert not TABLES & before
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
        with engine.connect() as conn:
            assert TABLES <= _tables(conn) and schema_diff(conn) == []
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "0061_model_capability_probes")
            assert _tables(conn) == before
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
    finally:
        engine.dispose()
        drop_schema(base, schema)
