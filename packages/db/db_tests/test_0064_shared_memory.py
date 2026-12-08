"""Migration 0064_shared_memory: from 0063, up, in step with the models, the constraints it carries, and down again."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from eap_db.metadata import schema_diff
from eap_db.testing import create_schema, drop_schema, schema_url

from .test_migrations import _base_url, requires_schema

NEW = {"memory_stores", "memory_records"}


def _tables(conn) -> set[str]:
    rows = conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"))
    return {r[0] for r in rows}


def _indexes(conn, table: str) -> dict[str, str]:
    rows = conn.execute(
        text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() AND tablename = :t"),
        {"t": table},
    )
    return {r[0]: r[1] for r in rows}


def _store(conn, tenant: str, name: str = "facts", archived: bool = False) -> str:
    store_id = str(uuid.uuid4())
    conn.execute(
        text("INSERT INTO memory_stores (id, tenant_id, name, embedding_model, dimensions, archived)"
             " VALUES (:i, :t, :n, 'openai:m', 1024, :a)"),
        {"i": store_id, "t": tenant, "n": name, "a": archived},
    )
    return store_id


def _record(conn, tenant: str, store_id: str, key: str, **columns) -> str:
    values = {"tenant_id": tenant, "store_id": store_id, "content": "x", "embedding_model": "openai:m",
              "dimensions": 768, "writer_kind": "agent", "writer_id": "a1", "idempotency_key": key, **columns}
    names = ", ".join(values)
    binds = ", ".join(f":{n}" for n in values)
    vector = "[" + ",".join(["0.1"] * 768) + "]"
    return str(conn.execute(
        text(f"INSERT INTO memory_records ({names}, embedding) VALUES ({binds}, CAST(:vector AS public.vector))"
             " RETURNING id"),
        {**values, "vector": vector},
    ).scalar_one())


@pytest.fixture
def schema_engine():
    base = _base_url()
    schema = f"eap_test_0064_{uuid.uuid4().hex[:8]}"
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
def test_upgrade_adds_the_two_tables_with_their_indexes_and_downgrade_removes_only_them(schema_engine):
    from alembic import command

    from eap_db import alembic_config

    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0063_authz_link_outbox")
        before = _tables(conn)
        assert not before & NEW
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "0064_shared_memory")
    with schema_engine.connect() as conn:
        assert _tables(conn) == before | NEW
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")  # the models describe the head
    with schema_engine.connect() as conn:
        assert schema_diff(conn) == []
        indexes = _indexes(conn, "memory_records")
        for dims in (768, 1024, 1536):
            definition = indexes[f"ix_memory_records_embedding_{dims}"]
            assert "USING hnsw" in definition and f"vector({dims})" in definition and f"dimensions = {dims}" in definition
        assert "USING gin" in indexes["ix_memory_records_content_tsv"]
    with schema_engine.begin() as conn:
        command.downgrade(alembic_config(conn), "0063_authz_link_outbox")
        assert _tables(conn) == before
    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")


@requires_schema
def test_the_database_enforces_names_keys_tenancy_and_writes_the_link_outbox(schema_engine):
    from alembic import command

    from eap_db import alembic_config

    with schema_engine.begin() as conn:
        command.upgrade(alembic_config(conn), "head")
    with schema_engine.begin() as conn:
        first = _store(conn, "t1")
        _store(conn, "t1", archived=True)  # an archived store does not hold its name
        _store(conn, "t2")
        other = _store(conn, "t1", "other")
        record = _record(conn, "t1", first, "k1")
        _record(conn, "t1", other, "k1")  # the idempotency key is per store

    def refused(statement):
        with pytest.raises(IntegrityError):
            with schema_engine.begin() as conn:
                statement(conn)

    refused(lambda c: _store(c, "t1"))  # a second live store of the name
    refused(lambda c: _record(c, "t1", first, "k1"))  # the key again
    refused(lambda c: _record(c, "t2", first, "k2"))  # another tenant's store
    refused(lambda c: _record(c, "t1", other, "k3", superseded_by=record))  # a successor in another store
    refused(lambda c: _record(c, "t1", first, "k4", superseded_by=record))  # superseded but not invalidated
    refused(lambda c: _record(c, "t1", first, "k5", trust="whatever"))

    with schema_engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT tenant_id, resource_id, op FROM authz_link_outbox WHERE kind = 'memory_store'")).all()
        assert ("t1", first, "link") in [tuple(r) for r in rows] and len(rows) == 4
        tsv = conn.execute(text("SELECT content_tsv::text FROM memory_records LIMIT 1")).scalar_one()
        assert tsv == "'x':1"
    with schema_engine.begin() as conn:
        conn.execute(text("DELETE FROM memory_records WHERE tenant_id = 't1' AND store_id = :s"), {"s": first})
        conn.execute(text("DELETE FROM memory_stores WHERE id = :s"), {"s": first})
        assert conn.execute(text(
            "SELECT count(*) FROM authz_link_outbox WHERE kind = 'memory_store' AND resource_id = :s AND op = 'unlink'"
        ), {"s": first}).scalar_one() == 1
