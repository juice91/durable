"""One document per source, relationship and URL (`eap_run_store.kb_shared_documents`): merging the copies an
earlier sync stored per part, linking, letting go, and finding the sheet by any of its parts."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from eap_db.testing import SCHEMA_ENV
from eap_run_store import KnowledgeStore
from eap_run_store.kb_shared_documents import SharedDocumentStore
from eap_run_store.kb_sources import ConnectionStore, EntityStore, SourceStore

from .test_knowledge_store import ingest, make_kb, search, vec

pytestmark = pytest.mark.skipif(
    not os.environ.get(SCHEMA_ENV), reason="needs the eap_db pytest plugin's migrated schema (dev Postgres)"
)

URL = "https://docs.example.com/lit/lm317.pdf"
REL = "datasheet"


class World:
    def __init__(self, engine):
        self.engine, self.tenant = engine, f"kb_sh_{uuid.uuid4().hex[:8]}"
        self.kb_store, self.ledger, self.shared = KnowledgeStore(engine), EntityStore(engine), SharedDocumentStore(engine)
        self.kb = make_kb(self.kb_store, self.tenant)
        connection = ConnectionStore(engine).create(
            self.tenant, name="vendor", kind="oauth2_client_credentials", base_url=None, config={},
            credential_refs={}, service="custom",
        )
        self.source = SourceStore(engine).create(
            self.tenant, knowledge_base_id=self.kb["id"], connection_id=connection.id, name="parts",
            kind="product_catalog", provider="fake", config={},
        )
        self.key = f"source:{self.source.id}:url:{REL}:0123456789abcdef"

    def part(self, name):
        return self.ledger.upsert_entity(self.tenant, self.source.id, entity_type="product", canonical_name=name).id

    def old_key(self, name):
        return f"source:{self.source.id}:product:{name}:{REL}"

    def copy(self, name, body="sheet", *, url=URL, finalize=True, etag=None):
        """What an earlier sync left: the part's own document and its ledger row."""
        entity, key = self.part(name), self.old_key(name)
        doc, _ = ingest(
            self.kb_store, self.tenant, self.kb, key, [f"{body} text"], hot=[1], finalize=finalize, url=url,
            metadata={"source": "kb_source", "source_id": self.source.id, "external_id": name, "relationship": REL},
        )
        self.ledger.upsert_document(self.tenant, entity, document_key=key, relationship=REL, source_url=url)
        self.ledger.mark_document_queued(
            self.tenant, entity, key, content_hash=doc["content_hash"], etag=etag, kb_document_id=doc["id"]
        )
        return entity, doc

    def fail(self, name):
        """Its ingest ended in an error."""
        with self.engine.begin() as conn:
            conn.execute(
                text("UPDATE kb_documents SET status = 'failed' WHERE tenant_id = :t AND document_key = :k"),
                {"t": self.tenant, "k": self.old_key(name)},
            )

    def merge(self, *, apply=True, url=URL):
        return self.shared.consolidate(
            self.tenant, self.kb["id"], self.source.id, REL, url, self.key, apply=apply
        )

    def keys(self):
        return sorted(d["document_key"] for d in self.kb_store.list_documents(self.tenant, self.kb["id"]))

    def rows(self, entity):
        return {r.document_key: r for r in self.ledger.list_documents(self.tenant, entity, REL)}

    def found(self, **flt):
        hits = search(self.kb_store, self.tenant, [self.kb["id"]], vec(1536, 1), metadata_filter=flt)
        return {h.document_key for h in hits}


@pytest.fixture
def world(engine):
    w = World(engine)
    yield w
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": w.tenant})
        conn.execute(text("DELETE FROM knowledge_bases WHERE tenant_id = :t"), {"t": w.tenant})
        conn.execute(text("DELETE FROM settings_connections WHERE tenant_id = :t"), {"t": w.tenant})


def test_merging_keeps_the_newest_ready_copy_under_the_new_key_without_a_new_version(world):
    a, _ = world.copy("A", "old")
    b, newest = world.copy("B", "newest", etag='"b"')
    c, _ = world.copy("C", "never ready", finalize=False)
    world.fail("C")
    dry = world.merge(apply=False)
    assert (dry.copies, dry.deleted, dry.linked, dry.skipped) == (3, 2, 3, None)
    assert len(world.keys()) == 3 and world.old_key("A") in world.rows(a)

    done = world.merge()
    assert (done.copies, done.deleted, done.linked, done.skipped) == (3, 2, 3, None)
    assert world.keys() == [world.key]
    kept = world.kb_store.get_document(world.tenant, world.kb["id"], world.key)
    assert kept["id"] == newest["id"] and kept["latest_version"] == 1 and kept["status"] == "ready"
    assert "external_id" not in kept["metadata"] and kept["metadata"]["source_id"] == world.source.id
    for entity in (a, b, c):
        [row] = world.rows(entity).values()
        assert (row.document_key, row.status, row.kb_document_id) == (world.key, "queued", kept["id"])
        assert (row.content_hash, row.etag) == (kept["content_hash"], '"b"')
    with world.engine.connect() as conn:
        left = conn.execute(
            text("SELECT count(*) FROM kb_chunks WHERE tenant_id = :t AND (document_id <> :d OR metadata ? 'external_id')"),
            {"t": world.tenant, "d": kept["id"]},
        ).scalar_one()
    assert left == 0
    again = world.merge()
    assert (again.copies, again.deleted, again.linked) == (1, 0, 0)


def test_merging_leaves_a_url_alone_while_an_ingest_works_on_a_copy_or_none_is_ready(world):
    world.copy("A")
    world.copy("B", "running", finalize=False)
    with world.engine.begin() as conn:  # pending, claimed just now by a run about to be created
        conn.execute(
            text("UPDATE kb_documents SET last_run_id = :r WHERE tenant_id = :t AND document_key = :k"),
            {"r": str(uuid.uuid4()), "t": world.tenant, "k": world.old_key("B")},
        )
    assert world.merge().skipped == "in_flight" and len(world.keys()) == 2
    other = "https://docs.example.com/lit/other.pdf"
    world.copy("C", url=other, finalize=False)
    world.fail("C")
    assert world.merge(url=other).skipped == "none_ready" and len(world.keys()) == 3


def test_merging_links_the_parts_that_found_the_knowledge_base_full(world):
    world.copy("A")
    waiting = world.part("W")
    world.ledger.upsert_document(world.tenant, waiting, document_key=world.old_key("W"), relationship=REL, source_url=URL)
    world.ledger.mark_document_failed(world.tenant, waiting, world.old_key("W"), "kb_capacity")
    assert world.merge().linked == 2
    [row] = world.rows(waiting).values()
    assert row.document_key == world.key and row.status == "queued" and row.error_code is None


def test_the_sheet_is_found_by_any_of_its_parts_and_only_by_them(world):
    world.copy("A")
    world.copy("B")
    world.copy("Z", "another", url="https://docs.example.com/lit/z.pdf")
    world.merge()
    assert world.found(external_id="A") == world.found(external_id="B") == {world.key}
    assert world.found(external_id=["B", "Z"]) == {world.key, world.old_key("Z")}
    assert world.found(external_id="NOPE") == set()
    assert world.found(external_id="A", relationship="errata") == set()


def test_a_document_goes_when_its_last_part_goes(world):
    a, _ = world.copy("A")
    b, _ = world.copy("B")
    world.merge()
    world.shared.release(world.tenant, world.kb["id"], a, world.key)
    assert world.keys() == [world.key] and world.rows(a)[world.key].status == "removed"
    assert world.found(external_id="A") == set() and world.found(external_id="B") == {world.key}
    world.shared.release(world.tenant, world.kb["id"], b, world.key)
    assert world.keys() == []


def test_another_tenant_sees_and_changes_nothing(world):
    a, _ = world.copy("A")
    world.copy("B")
    other = "kb_sh_other"
    assert world.shared.consolidate(other, world.kb["id"], world.source.id, REL, URL, world.key).copies == 0
    assert world.shared.document_urls(other, world.kb["id"], world.source.id, [REL]) == []
    assert world.shared.document_urls(world.tenant, world.kb["id"], world.source.id, [REL]) == [(REL, URL)]
    world.shared.release(other, world.kb["id"], a, world.old_key("A"))
    assert len(world.keys()) == 2
