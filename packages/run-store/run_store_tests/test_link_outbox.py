"""The resource link outbox (eap_run_store.link_outbox, 0063_authz_link_outbox): the database writes a row for every
linked resource that is inserted or deleted, whoever writes it, and the claim hands a resource's rows out in order."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_db.testing import delete_tenant_rows
from eap_run_store.iam_catalog import RunStoreCatalog, linked_tables
from eap_run_store.link_outbox import LINK, UNLINK, LinkOutboxStore

from .test_iam_catalog import TABLES, _seed

LEASE = timedelta(minutes=5)


@pytest.fixture
def tenant(engine):
    name = f"outbox_{uuid4().hex[:8]}"
    _forget(engine)  # claims are not tenant-scoped: start from an empty outbox
    yield name
    with engine.begin() as conn:
        delete_tenant_rows(conn, name, *TABLES)
    _forget(engine)


def _forget(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM authz_link_outbox"))


def rows(engine, tenant: str) -> list[tuple[str, str, str]]:
    with engine.connect() as conn:
        found = conn.execute(
            text("SELECT op, kind, resource_id FROM authz_link_outbox WHERE tenant_id = :t ORDER BY id"), {"t": tenant})
        return [tuple(r) for r in found]


def _secret(conn, tenant: str, name: str) -> None:
    conn.execute(
        text("INSERT INTO tenant_secrets (tenant_id, name, ciphertext, key_id, created_by) VALUES (:t, :n, :c, 'k', 'x')"
             " ON CONFLICT (tenant_id, name) DO UPDATE SET ciphertext = excluded.ciphertext"),
        {"t": tenant, "n": name, "c": b"x"},
    )


def test_every_kind_of_the_catalog_has_its_triggers(engine):
    """The guard: a kind added to `iam_catalog` needs insert, delete and key-change triggers (a new migration)."""
    with engine.connect() as conn:
        found = conn.execute(text(
            "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t"
            " JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = current_schema() AND t.tgname LIKE 'trg_authz_link_%'")).all()
    triggers = {(table, name): definition for table, name, definition in found}
    for kind, table in linked_tables().items():
        for event, name in (("AFTER INSERT", "insert"), ("AFTER DELETE", "delete"), ("AFTER UPDATE OF", "rekey")):
            definition = triggers.get((table, f"trg_authz_link_{name}"), "")
            assert event in definition and f"'{kind}'" in definition, f"{kind}: no {name} trigger on {table}"


def test_inserting_each_kind_by_raw_sql_asks_for_exactly_the_catalogs_links(engine, tenant):
    _seed(engine, tenant, "boss@example.com")
    listed = {(LINK, r.kind, r.id) for r in RunStoreCatalog(engine).entries(tenant)}
    assert {kind for _, kind, _ in listed} == set(linked_tables())
    found = rows(engine, tenant)
    assert len(found) == len(listed) and set(found) == listed


def test_deleting_each_kind_asks_for_its_unlink(engine, tenant):
    _seed(engine, tenant, "boss@example.com")
    listed = {(r.kind, r.id) for r in RunStoreCatalog(engine).entries(tenant)}
    _forget(engine)
    with engine.begin() as conn:
        delete_tenant_rows(conn, tenant, *TABLES)
    assert {(kind, i) for op, kind, i in rows(engine, tenant) if op == UNLINK} == listed
    assert len(rows(engine, tenant)) == len(listed)


def test_the_outbox_row_belongs_to_the_rows_transaction(engine, tenant):
    with engine.connect() as conn:
        _secret(conn, tenant, "token")
        conn.rollback()
    assert rows(engine, tenant) == []


def test_an_update_asks_for_nothing_unless_the_tenant_or_id_changes(engine, tenant):
    with engine.begin() as conn:
        _secret(conn, tenant, "token")
        _secret(conn, tenant, "token")  # the upsert that replaces a value
        conn.execute(text("UPDATE tenant_secrets SET tags = ARRAY['a'], name = name WHERE tenant_id = :t"), {"t": tenant})
    assert rows(engine, tenant) == [(LINK, "secret", "token")]
    with engine.begin() as conn:
        conn.execute(text("UPDATE tenant_secrets SET name = 'renamed' WHERE tenant_id = :t"), {"t": tenant})
    assert rows(engine, tenant)[1:] == [(UNLINK, "secret", "token"), (LINK, "secret", "renamed")]


def test_a_claimed_row_is_not_handed_out_again_until_its_lease_ends(engine, tenant):
    store = LinkOutboxStore(engine)
    with engine.begin() as conn:
        _secret(conn, tenant, "a")
    [claimed] = store.claim(10, LEASE)
    assert (claimed.tenant_id, claimed.kind, claimed.resource_id, claimed.op, claimed.attempts) == (
        tenant, "secret", "a", LINK, 0)
    assert store.claim(10, LEASE) == []
    store.release([claimed.id])
    assert [r.id for r in store.claim(10, timedelta(0))] == [claimed.id]
    assert [r.id for r in store.claim(10, LEASE)] == [claimed.id]  # a lease that ended
    store.finish([claimed.id])
    assert rows(engine, tenant) == []


def test_a_later_row_of_a_resource_waits_for_the_earlier_one(engine, tenant):
    store = LinkOutboxStore(engine)
    with engine.begin() as conn:
        _secret(conn, tenant, "a")
        _secret(conn, tenant, "b")
    [link_a] = store.claim(1, LEASE)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM tenant_secrets WHERE tenant_id = :t AND name = 'a'"), {"t": tenant})
    assert [(r.resource_id, r.op) for r in store.claim(10, LEASE)] == [("b", LINK)]
    store.fail(link_a.id, "PolicyUnavailable", timedelta(minutes=5))
    assert store.claim(10, LEASE) == []  # backing off: its unlink waits behind it
    with engine.begin() as conn:
        found = conn.execute(
            text("UPDATE authz_link_outbox SET next_attempt_at = now() WHERE id = :i RETURNING attempts, last_error_code"),
            {"i": link_a.id}).one()
    assert tuple(found) == (1, "PolicyUnavailable")
    assert [(r.resource_id, r.op) for r in store.claim(10, LEASE)] == [("a", LINK), ("a", UNLINK)]


def test_settle_removes_a_resources_rows_unless_a_tick_has_them(engine, tenant):
    store = LinkOutboxStore(engine)
    with engine.begin() as conn:
        _secret(conn, tenant, "a")
        conn.execute(text("DELETE FROM tenant_secrets WHERE tenant_id = :t"), {"t": tenant})
        _secret(conn, tenant, "b")
    pending = store.pending(tenant, "secret", "a")
    assert len(pending) == 2
    [head] = store.claim(1, LEASE)
    assert head.id == pending[0]
    assert store.settle(pending) is False and len(rows(engine, tenant)) == 3  # the tick finishes them
    store.release([head.id])
    assert store.settle(pending) is True
    assert rows(engine, tenant) == [(LINK, "secret", "b")]
    assert store.settle(pending) is False and store.settle([]) is False
