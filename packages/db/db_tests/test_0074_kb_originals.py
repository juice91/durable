"""0074_kb_originals: a document's original may live in the blob store (`kb_documents.original_*`, `content`
nullable) and `kb_original_blobs` is the ledger of every key written."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from eap_db.testing import SCHEMA_ENV, create_schema, drop_schema, schema_url

pytestmark = pytest.mark.skipif(
    not os.environ.get(SCHEMA_ENV), reason="needs the eap_db pytest plugin's migrated schema (dev Postgres)"
)


def _base_url() -> str:
    url = make_url(os.environ.get("EAP_TEST_DATABASE_URL", ""))
    return url.set(query={k: v for k, v in url.query.items() if k != "options"}).render_as_string(hide_password=False)


def _old_release_insert(conn, key: str) -> None:
    """A document as the previous release writes it: content, no original_* columns."""
    conn.execute(text(
        "INSERT INTO kb_documents (id, tenant_id, kb_id, document_key, title, mime_type, content, content_hash)"
        " VALUES (gen_random_uuid(), 't1', (SELECT id FROM knowledge_bases WHERE tenant_id = 't1'), :k, :t,"
        " 'text/markdown', 'body', 'h')"), {"k": key, "t": key})


def test_upgrade_adds_the_columns_without_rewriting_and_downgrade_refuses_to_lose_originals():
    from alembic import command

    from eap_db import alembic_config

    base = _base_url()
    schema = f"eap_test_0074_{uuid.uuid4().hex[:8]}"
    admin = create_engine(base)
    with admin.begin() as conn:
        create_schema(conn, schema)
    engine = create_engine(schema_url(base, schema))
    filenode = text("SELECT pg_relation_filenode('kb_documents')")
    try:
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0073_connection_services")
            conn.execute(text(
                "INSERT INTO knowledge_bases (id, tenant_id, name, embedding_model, dimensions, chunking)"
                " VALUES (gen_random_uuid(), 't1', 'kb', 'test:m', 768, '{}')"))
            _old_release_insert(conn, "before")
            node = conn.execute(filenode).scalar()
        with engine.begin() as conn:
            command.upgrade(alembic_config(conn), "0074_kb_originals")
        with engine.begin() as conn:
            assert conn.execute(filenode).scalar() == node  # no table rewrite
            assert conn.execute(text("SELECT content, original_key FROM kb_documents")).one() == ("body", None)
            _old_release_insert(conn, "after")
            conn.execute(text(
                "INSERT INTO kb_original_blobs (tenant_id, blob_key) VALUES ('t1', 'kb-originals/t1/x')"))
            conn.execute(text(
                "UPDATE kb_documents SET content = NULL, original_key = 'kb-originals/t1/x', original_size = 4,"
                " original_sha256 = 'h' WHERE document_key = 'after'"))
        with pytest.raises(Exception, match="blob store"):
            with engine.begin() as conn:
                command.downgrade(alembic_config(conn), "0073_connection_services")
        with engine.begin() as conn:
            conn.execute(text("UPDATE kb_documents SET content = 'body' WHERE document_key = 'after'"))
            command.downgrade(alembic_config(conn), "0073_connection_services")
        with engine.begin() as conn:
            assert conn.execute(text("SELECT count(*) FROM kb_documents")).scalar() == 2
    finally:
        engine.dispose()
        drop_schema(base, schema)
        admin.dispose()
