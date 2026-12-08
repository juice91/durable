"""Migration 0063_authz_link_outbox: from 0062, up, in step with the models, down again, and up once more."""

from __future__ import annotations

import uuid

from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

TRIGGERS = (
    "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
    " JOIN pg_namespace n ON n.oid = c.relnamespace"
    " WHERE n.nspname = current_schema() AND t.tgname LIKE 'trg_authz_link_%'"
)


def _tables(conn) -> set[str]:
    rows = conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"))
    return {r[0] for r in rows}


@requires_schema
def test_upgrade_adds_the_outbox_and_its_triggers_and_downgrade_removes_only_them():
    from alembic import command

    from eap_db import alembic_config

    base = _base_url()
    schema = f"eap_test_0063_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    admin.dispose()
    engine = create_engine(schema_url(base, schema))
    try:
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0062_import_resolutions")
            before = _tables(conn)
            assert "authz_link_outbox" not in before
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0063_authz_link_outbox")
        with engine.connect() as conn:
            assert _tables(conn) == before | {"authz_link_outbox"}
            assert conn.execute(text(TRIGGERS)).scalar_one() == 21  # insert, delete, key change on seven tables
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")  # the models describe the head
        with engine.connect() as conn:
            assert schema_diff(conn) == []
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "0062_import_resolutions")
            assert _tables(conn) == before and conn.execute(text(TRIGGERS)).scalar_one() == 0
            assert conn.execute(text(
                "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
                " WHERE n.nspname = current_schema() AND p.proname = 'authz_link_outbox_record'")).scalar_one() == 0
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
    finally:
        engine.dispose()
        drop_schema(base, schema)
