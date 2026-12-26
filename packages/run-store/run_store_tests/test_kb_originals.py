"""Where a document's original lives (`eap_run_store.kb_originals`): the row, the ledger of blob keys, and
the sweep's bookkeeping. The store does no blob I/O; writes, reads and deletes are passed in."""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from eap_db.testing import SCHEMA_ENV
from eap_run_store import KnowledgeStore
from eap_run_store import kb_originals as o
from eap_schemas.knowledge import original_blob_key

pytestmark = pytest.mark.skipif(
    not os.environ.get(SCHEMA_ENV), reason="needs the eap_db pytest plugin's migrated schema (dev Postgres)"
)

DAY = timedelta(days=1)


class World:
    def __init__(self, engine):
        self.engine, self.tenant = engine, f"kb_o_{uuid.uuid4().hex[:8]}"
        self.store, self.ledger = KnowledgeStore(engine), o.OriginalLedger(engine)
        self.kb = self.store.create_knowledge_base(
            self.tenant, name="kb", embedding_model="openai:m", dimensions=768)["id"]
        self.blobs: dict[str, bytes] = {}
        self.now = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def save(self, data: bytes, kb=None):
        return o.save_original(self.ledger, self.blobs.__setitem__, self.tenant, kb or self.kb, data)

    def put(self, key, content):
        """A document as an upload writes it, then moved: the only way a row comes to name a blob."""
        document = self.store.put_document(
            self.tenant, self.kb, document_key=key, title=key, content=content, mime_type="text/markdown"
        ).document
        return self.move(document, content)

    def move(self, document, content):
        original = self.save(content.encode())
        assert self.store.move_original(
            self.tenant, document["id"], original=original, latest_version=document["latest_version"],
            mime_type=document["mime_type"], content_hash=document["content_hash"],
            content_md5=hashlib.md5(content.encode()).hexdigest())
        return original

    def row(self, key):
        with self.engine.connect() as conn:
            return conn.execute(text(
                "SELECT content, original_key, original_size, original_sha256 FROM kb_documents"
                " WHERE tenant_id = :t AND document_key = :k"), {"t": self.tenant, "k": key}).mappings().one()

    def sweep(self, now, days=30):
        """One whole sweep at `now`; the keys it deleted."""
        deleted = []
        self.ledger.mark(now)
        for tenant, key, _ in self.ledger.expired(now - days * DAY, limit=1000):
            if tenant != self.tenant:
                continue
            if self.ledger.delete_expired(tenant, key, now - days * DAY, self.blobs.pop) == "deleted":
                deleted.append(key)
        return deleted


@pytest.fixture
def world(engine):
    w = World(engine)
    yield w
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM knowledge_bases WHERE tenant_id = :t"), {"t": w.tenant})
        conn.execute(text("DELETE FROM kb_original_blobs WHERE tenant_id = :t"), {"t": w.tenant})


def test_a_row_with_an_original_holds_its_key_size_and_hash_and_no_content(world):
    original = world.put("a", "hello")
    digest = hashlib.sha256(b"hello").hexdigest()
    assert original == o.Original(original_blob_key(world.tenant, world.kb, digest), 5, digest)
    assert dict(world.row("a")) == {
        "content": None, "original_key": original.key, "original_size": 5, "original_sha256": digest}
    doc = world.store.get_document(world.tenant, world.kb, "a", include_content=True)
    assert doc["content"] is None and doc["original_key"] == original.key
    assert "original_key" not in world.store.get_document(world.tenant, world.kb, "a")


def test_the_blob_is_written_before_the_row_and_registered_before_the_blob(world):
    seen = []

    def write(key, data):
        with world.engine.connect() as conn:
            seen.append(conn.execute(text(
                "SELECT count(*) FROM kb_original_blobs WHERE tenant_id = :t AND blob_key = :k"),
                {"t": world.tenant, "k": key}).scalar())
            seen.append(conn.execute(text("SELECT count(*) FROM kb_documents WHERE tenant_id = :t"),
                                     {"t": world.tenant}).scalar())

    o.save_original(world.ledger, write, world.tenant, world.kb, b"x")
    assert seen == [1, 0]


def test_a_move_that_stops_between_blob_and_row_leaves_a_blob_the_sweep_removes(world):
    original = world.save(b"never named")
    assert world.sweep(world.now) == []  # first seen without a row: the days start now
    assert world.sweep(world.now + 29 * DAY) == []
    assert world.sweep(world.now + 31 * DAY) == [original.key] and original.key not in world.blobs


def test_replacing_and_deleting_keep_the_old_blob_for_the_retention_days(world):
    first = world.put("a", "one")
    second = world.put("a", "two")
    assert world.sweep(world.now) == []
    assert first.key in world.blobs
    assert world.sweep(world.now + 31 * DAY) == [first.key]
    assert world.store.delete_document(world.tenant, world.kb, "a")
    later = world.now + 40 * DAY
    assert world.sweep(later) == [] and second.key in world.blobs
    assert world.sweep(later + 31 * DAY) == [second.key]


def test_deleting_the_knowledge_base_releases_every_blob(world):
    keys = {world.put("a", "one").key, world.put("b", "two").key}
    assert world.store.delete_knowledge_base(world.tenant, world.kb)
    assert world.sweep(world.now) == []
    assert set(world.sweep(world.now + 31 * DAY)) == keys and world.blobs == {}


def test_a_key_two_documents_name_stays_while_one_of_them_does(world):
    key = world.put("a", "same").key
    assert world.put("b", "same").key == key
    world.store.delete_document(world.tenant, world.kb, "a")
    world.sweep(world.now)
    assert world.sweep(world.now + 100 * DAY) == [] and key in world.blobs
    world.store.delete_document(world.tenant, world.kb, "b")
    world.sweep(world.now + 101 * DAY)
    assert world.sweep(world.now + 132 * DAY) == [key]


def test_a_key_named_again_on_the_last_day_starts_over(world):
    key = world.put("a", "one").key
    world.store.delete_document(world.tenant, world.kb, "a")
    world.sweep(world.now)
    assert world.put("a", "one").key == key
    assert world.sweep(world.now + 31 * DAY) == []
    world.store.delete_document(world.tenant, world.kb, "a")
    world.sweep(world.now + 32 * DAY)
    assert world.sweep(world.now + 61 * DAY) == [] and world.sweep(world.now + 63 * DAY) == [key]


def test_a_claim_alone_protects_a_blob_that_was_about_to_go(world):
    """The move claimed and wrote, and has not committed its row yet."""
    key = world.save(b"again").key
    world.sweep(world.now)
    world.save(b"again")
    assert world.sweep(world.now + 31 * DAY) == [] and key in world.blobs


def test_delete_expired_rechecks_and_keeps_a_key_that_got_a_row(world):
    original = world.save(b"late")
    world.ledger.mark(world.now)
    document = world.store.put_document(world.tenant, world.kb, document_key="d", title="d", content="late",
                                        mime_type="text/markdown").document
    assert world.store.move_original(
        world.tenant, document["id"], original=original, latest_version=1, mime_type="text/markdown",
        content_hash=document["content_hash"], content_md5=hashlib.md5(b"late").hexdigest())
    cutoff = world.now + DAY
    assert world.ledger.delete_expired(world.tenant, original.key, cutoff, world.blobs.pop) == "named"
    assert original.key in world.blobs


def test_a_blob_delete_that_fails_keeps_the_ledger_row_for_the_next_run(world):
    original = world.save(b"stuck")
    world.ledger.mark(world.now)

    def fail(key):
        raise RuntimeError("store down")

    with pytest.raises(RuntimeError):
        world.ledger.delete_expired(world.tenant, original.key, world.now + DAY, fail)
    assert (world.tenant, original.key) in [(t, k) for t, k, _ in world.ledger.expired(world.now + DAY, limit=1000)]


def test_expired_pages_by_a_cursor(world):
    keys = sorted(world.save(bytes([i])).key for i in range(5))
    world.ledger.mark(world.now)
    cutoff, seen, after = world.now + DAY, [], None
    while page := world.ledger.expired(cutoff, limit=2, after=after):
        seen += [k for t, k, _ in page if t == world.tenant]
        after = page[-1]
    assert sorted(seen) == keys


def test_load_reads_the_column_first_and_then_the_blob(world):
    world.put("a", "from blob")
    doc = world.store.get_document(world.tenant, world.kb, "a", include_content=True)
    assert o.original_data(doc, lambda k, size, sha: world.blobs[k]) == b"from blob"
    assert o.original_data({**doc, "content": "column"}, None) is None


def test_load_refuses_a_key_that_is_not_this_documents(world):
    world.put("a", "mine")
    doc = world.store.get_document(world.tenant, world.kb, "a", include_content=True)
    other = original_blob_key("another_tenant", world.kb, doc["original_sha256"])
    with pytest.raises(o.ForeignOriginalKey):
        o.original_data({**doc, "original_key": other}, lambda *a: b"their bytes")


def test_a_previous_release_reupload_of_a_moved_document_wins(world):
    """The old code writes content and leaves the key: the column is the newer original."""
    world.put("a", "old bytes")
    with world.engine.begin() as conn:
        conn.execute(text(
            "UPDATE kb_documents SET content = 'new bytes', latest_version = 2 WHERE tenant_id = :t"),
            {"t": world.tenant})
    doc = world.store.get_document(world.tenant, world.kb, "a", include_content=True)
    assert doc["content"] == "new bytes" and o.original_data(doc, None) is None
