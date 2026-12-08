"""Migration 0068_oauth_client_delete: from 0067, up, in step with the models, and down again."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema


def _has_deleted_at(conn) -> bool:
    return conn.execute(text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = 'mcp_oauth_clients' AND column_name = 'deleted_at'"
    )).first() is not None


@pytest.fixture
def schema_engine():
    base = _base_url()
    schema = f"eap_test_0068_{uuid.uuid4().hex[:8]}"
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
def test_upgrade_adds_a_nullable_deleted_at_and_downgrade_removes_it(schema_engine):
    from alembic import command

    from eap_db import alembic_config

    insert = text(
        "INSERT INTO mcp_oauth_clients (id, name, token_endpoint_auth_method) VALUES (:i, 'Chat', 'none')"
    )
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0067_mcp_oauth")
        assert not _has_deleted_at(conn)
        conn.execute(insert, {"i": "oc_before"})
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")
        assert _has_deleted_at(conn)
        # The previous release writes without the column; a client from before is not deleted.
        conn.execute(insert, {"i": "oc_old_release"})
        assert conn.execute(text("SELECT count(*) FROM mcp_oauth_clients WHERE deleted_at IS NULL")).scalar_one() == 2
        assert schema_diff(conn) == []
    with schema_engine.begin() as conn:
        command.downgrade(alembic_config(conn), "0067_mcp_oauth")
        assert not _has_deleted_at(conn)
