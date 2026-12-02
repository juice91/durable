"""Migration 0059_secret_tags: existing secrets get no tags, a release that does not know the column still inserts,
the schema matches the models, and the column goes away on downgrade."""

from __future__ import annotations

import uuid

from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

_INSERT = text(
    "INSERT INTO tenant_secrets (tenant_id, name, ciphertext, key_id, created_by) "
    "VALUES ('t1', :n, :c, 'k', 'alice')"
)


def _columns(conn) -> set[str]:
    rows = conn.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'tenant_secrets' AND table_schema = current_schema()"
    ))
    return {r[0] for r in rows}


@requires_schema
def test_upgrade_adds_an_empty_tag_list_and_downgrade_removes_it():
    from alembic import command

    from eap_db import alembic_config

    base = _base_url()
    schema = f"eap_test_0059_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    admin.dispose()
    engine = create_engine(schema_url(base, schema))
    try:
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0058_workflow_imports")
            before = _columns(conn)
            assert "tags" not in before
            conn.execute(_INSERT, {"n": "old", "c": b"\x00" * 20})
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
        with engine.begin() as conn:
            conn.execute(_INSERT, {"n": "previous-release", "c": b"\x00" * 20})  # no tags column named
            assert conn.execute(text("SELECT tags FROM tenant_secrets ORDER BY name")).scalars().all() == [[], []]
            assert schema_diff(conn) == []
        with engine.begin() as conn:
            command.downgrade(alembic_config(conn), "0058_workflow_imports")
            assert _columns(conn) == before
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "head")
    finally:
        engine.dispose()
        drop_schema(base, schema)
