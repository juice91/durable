"""KnowledgeStore.search: a small knowledge base in a large shared HNSW index still fills top_k
(it is searched exactly, RM checkpoint review)."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import event, text

from eap_db.testing import SCHEMA_ENV
from eap_run_store import knowledge as knowledge_module

from .test_knowledge_store import chunk, isolated_store, make_kb, vec  # noqa: F401  (fixture re-export)

pytestmark = pytest.mark.skipif(
    not os.environ.get(SCHEMA_ENV), reason="needs the eap_db pytest plugin's migrated schema (dev Postgres)"
)

DIMS = 768
MODEL = "test:hash768"
FOREIGN_ROWS = 3000


def _ingest_many(store, tenant, kb, key, vectors):
    put = store.put_document(
        tenant, kb["id"], document_key=key, title=key, content="x", mime_type="text/markdown",
        source_url="https://example.test/doc",
    )
    doc, version = put.document, put.document["latest_version"]
    gen = store.get_knowledge_base(tenant, kb["id"])["active_generation"]
    store.upsert_chunks(tenant, doc["id"], version, gen, [chunk(i, f"body {key} {i}", f"S{i}") for i in range(len(vectors))], metadata={})
    while True:
        batch = store.next_unembedded_batch(tenant, kb["id"], gen, document_id=doc["id"], doc_version=version)
        if not batch:
            break
        store.write_embeddings(tenant, kb["id"], gen, {c.id: vectors[c.ordinal] for c in batch}, embedding_model=MODEL)
    assert store.finalize_document(tenant, doc["id"], version, gen, embedding_model=MODEL).status == "switched"


def _no_sort(dbapi_connection, _record):
    with dbapi_connection.cursor() as cur:
        cur.execute("SET enable_sort = off")
    dbapi_connection.commit()


@pytest.fixture
def crowded(isolated_store):
    """A foreign tenant with FOREIGN_ROWS chunks all nearer to the query than any of ours, and our
    small knowledge base (8 chunks), in one throwaway schema (so the plan does not depend on other
    tests' rows)."""
    store = isolated_store
    ours, foreign = f"kb_t_{uuid.uuid4().hex[:8]}", f"kb_f_{uuid.uuid4().hex[:8]}"
    fkb = make_kb(store, foreign, name="big", model=MODEL, dims=DIMS)
    _ingest_many(store, foreign, fkb, "big", [vec(DIMS, 1, 2 + (i % 500), noise=0.0) for i in range(FOREIGN_ROWS)])
    kb = make_kb(store, ours, name="small", model=MODEL, dims=DIMS)
    _ingest_many(store, ours, kb, "small", [vec(DIMS, 600 + i, 700 + i) for i in range(8)])
    with store.engine.begin() as conn:
        conn.execute(text("ANALYZE kb_chunks"))
    # On a table this small the planner would rather read the kb's few rows by a btree and sort
    # them (exact anyway). A large shared table makes it walk the HNSW index instead; penalising
    # explicit sorts (this throwaway engine only) gives that plan here.
    store.engine.dispose()
    event.listen(store.engine, "connect", _no_sort)
    plan = store.explain_search(ours, [kb["id"]], vec(DIMS, 1), embedding_model=MODEL, top_k=5, disable_seqscan=False,
                                exact=False)
    assert f"ix_kb_chunks_embedding_{DIMS}" in plan, plan  # precondition: the ANN query walks the shared index
    return store, ours, kb


def test_small_kb_fills_top_k_in_a_crowded_index(crowded, monkeypatch):
    store, tenant, kb = crowded
    # A low scan cap stands in for a shared index far larger than this test can build.
    monkeypatch.setattr(knowledge_module, "HNSW_MAX_SCAN_TUPLES", 200)
    hits = store.search(tenant, [kb["id"]], vec(DIMS, 1), embedding_model=MODEL, top_k=5)
    assert len(hits) == 5
    assert all(h.kb_id == kb["id"] for h in hits)
    assert [h.distance for h in hits] == sorted(h.distance for h in hits)


def test_no_exact_search_above_the_exact_search_limit(crowded, monkeypatch):
    store, tenant, kb = crowded
    monkeypatch.setattr(knowledge_module, "HNSW_MAX_SCAN_TUPLES", 200)
    monkeypatch.setenv("EAP_KB_EXACT_SEARCH_MAX_CHUNKS", "4")  # our 8 chunks count as "large"
    hits = store.search(tenant, [kb["id"]], vec(DIMS, 1), embedding_model=MODEL, top_k=5)
    assert len(hits) < 5  # the ANN result as is: exact search is only for small sets


def test_exact_search_does_not_use_the_hnsw_index(crowded):
    store, tenant, kb = crowded
    plan = store.explain_search(tenant, [kb["id"]], vec(DIMS, 1), embedding_model=MODEL, top_k=5, exact=True)
    assert f"ix_kb_chunks_embedding_{DIMS}" not in plan, plan


def test_the_chunk_count_is_bounded_and_filters_by_tenant_filter_and_kind(isolated_store):
    store = isolated_store
    tenant = f"kb_c_{uuid.uuid4().hex[:8]}"
    kb = make_kb(store, tenant, name="counted", model=MODEL, dims=DIMS)
    _ingest_many(store, tenant, kb, "doc", [vec(DIMS, i, 50 + i) for i in range(3)])

    def count(limit, metadata_filter=None, kind=None, as_tenant=tenant):
        with store.Session() as session:
            prepared, _ = store._prepare_search(
                session, as_tenant, [kb["id"]], vec(DIMS, 1), MODEL, 5, None, metadata_filter, kind,
            )
            if prepared is None:  # nothing of this tenant to search
                return 0, []
            _, _, counts, params = prepared
            found = [session.execute(text(sql), {**params, "bound": limit + 1}).scalar_one() for sql in counts]
        return found[-1], counts

    assert count(10)[0] == 3 and len(count(10)[1]) == 1
    assert count(1)[0] == 2  # counted up to limit + 1 only
    assert count(10, as_tenant="kb_other_tenant")[0] == 0
    assert count(10, {"missing": "x"})[0] == 0
    assert count(10, kind="image")[0] == 0
    found, statements = count(10, kind="text")
    assert found == 3 and "kind = 'text'" in statements[-1]  # in the statement itself: a kind's partial index can match
