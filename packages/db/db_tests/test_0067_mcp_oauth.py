"""Migration 0067_mcp_oauth: from 0066, up, in step with the models, and down again."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

TABLES = {"mcp_oauth_clients", "mcp_oauth_requests", "mcp_oauth_grants", "mcp_oauth_codes", "mcp_oauth_tokens"}


def _tables(conn) -> set[str]:
    rows = conn.execute(text(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
    ))
    return {r[0] for r in rows}


def _has_column(conn, table: str, column: str) -> bool:
    return conn.execute(text(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = :t AND column_name = :c"
    ), {"t": table, "c": column}).first() is not None


@pytest.fixture
def schema_engine():
    base = _base_url()
    schema = f"eap_test_0067_{uuid.uuid4().hex[:8]}"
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
def test_upgrade_adds_the_tables_and_columns_and_downgrade_removes_them(schema_engine):
    from alembic import command

    from eap_db import alembic_config

    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0066_api_key_memory_stores")
        assert not TABLES & _tables(conn)
        assert not _has_column(conn, "api_keys", "oauth_grant_id")
        # A key from before the migration.
        conn.execute(text(
            "INSERT INTO api_keys (id, tenant_id, name, secret_hash, created_by) VALUES (:i, 't1', 'k', :h, 'u')"
        ), {"i": "a" * 24, "h": "b" * 64})
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")
    with schema_engine.connect() as conn:
        assert TABLES <= _tables(conn)
        assert _has_column(conn, "api_keys", "oauth_grant_id") and _has_column(conn, "conversations", "oauth_grant_id")
        assert conn.execute(text("SELECT oauth_grant_id FROM api_keys")).scalar_one() is None
        assert schema_diff(conn) == []
    with schema_engine.begin() as conn:
        command.downgrade(alembic_config(conn), "0066_api_key_memory_stores")
        assert not TABLES & _tables(conn)
        assert not _has_column(conn, "api_keys", "oauth_grant_id") and not _has_column(conn, "conversations", "oauth_grant_id")
        assert conn.execute(text("SELECT count(*) FROM api_keys")).scalar_one() == 1
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")


@requires_schema
def test_a_backing_key_row_without_an_expiry_or_with_a_forbidden_scope_is_refused(schema_engine):
    from alembic import command
    from sqlalchemy.exc import IntegrityError

    from eap_db import alembic_config

    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")
    insert = text(
        "INSERT INTO api_keys (id, tenant_id, name, secret_hash, created_by, scopes, expires_at, oauth_grant_id)"
        " VALUES (:i, 't1', 'k', :h, 'u', CAST(:s AS jsonb), CAST(:e AS timestamptz), 'og_1')"
    )
    row = {"i": "c" * 24, "h": "d" * 64, "s": '["mcp","architect"]', "e": "2030-01-01T00:00:00Z"}
    with schema_engine.begin() as conn:
        conn.execute(insert, row)
    for bad in ({"e": None}, {"s": '["mcp","publish"]'}, {"s": '["approvals:own"]'}, {"s": '["architect","otlp"]'}):
        with pytest.raises(IntegrityError):
            with schema_engine.begin() as conn:
                conn.execute(insert, {**row, "i": "e" * 24, **bad})
