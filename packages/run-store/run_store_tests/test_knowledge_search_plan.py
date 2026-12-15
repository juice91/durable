"""KnowledgeStore.search: when it walks the HNSW index and when it searches exactly, the planner's row
estimate for the index query, and the recall of the index path against an exact search.

The plan tests need a table the planner would not rather scan. Vectors are stored out of line (TOAST),
and the planner does not count the cost of reading them, so a few thousand short rows look almost free
to scan. The data set here therefore keeps a long `content` in the row (STORAGE PLAIN, one row a
page): the table's size on disk is then what its cost estimate says, and 4,000 rows are enough for the
index to win clearly (its estimate is about half of the scan's). `knowledge_bases` is left as
autovacuum leaves a table of a few rows, never analyzed; `kb_documents` and `kb_chunks` are analyzed,
as they are on an installation with real data."""

from __future__ import annotations

import math
import os
import random
import re
import uuid

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

from eap_db.testing import SCHEMA_ENV, create_migrated_schema, drop_schema
from eap_run_store import KnowledgeStore

from .conftest import DATABASE_URL
from .test_knowledge_store import MODEL_768, chunk, ingest, make_kb, search, store, tenant, vec  # noqa: F401
from .test_knowledge_store import _cleanup, other_tenant  # noqa: F401  (fixtures of `store`)

pytestmark = pytest.mark.skipif(
    not os.environ.get(SCHEMA_ENV), reason="needs the eap_db pytest plugin's migrated schema (dev Postgres)"
)

DIMS = 768
ROWS = 4000
DOCUMENTS = 100  # over autovacuum's threshold of 50 rows, as on an installation that holds this much
INDEX = f"ix_kb_chunks_embedding_{DIMS}"
BOUND_ENV = "EAP_KB_EXACT_SEARCH_MAX_CHUNKS"
BELOW_THE_SET, ABOVE_THE_SET = "1000", "20000"  # exact-search bounds around the ROWS chunks
TENANT = "kb_plan"


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


def _clustered(rng: random.Random, count: int) -> tuple[list[list[float]], list[list[float]]]:
    """`count` vectors with the structure embeddings have (clusters that vary in a few directions, and
    5% exact duplicates), and 30 queries near them."""
    clusters = []
    for _ in range(40):
        centre = _unit([rng.gauss(0, 1) for _ in range(DIMS)])
        clusters.append((centre, [_unit([rng.gauss(0, 1) for _ in range(DIMS)]) for _ in range(12)]))

    def near(vector: list[float], directions: list[list[float]], scale: float) -> list[float]:
        weights = [rng.gauss(0, scale) for _ in directions]
        return _unit([x + sum(w * d[i] for w, d in zip(weights, directions)) for i, x in enumerate(vector)])

    rows, of = [], []
    for _ in range(count):
        if rows and rng.random() < 0.05:
            i = rng.randrange(len(rows))
            rows.append(rows[i])
            of.append(of[i])
            continue
        cluster = rng.randrange(len(clusters))
        rows.append(near(*clusters[cluster], 0.25))
        of.append(cluster)
    queries = []
    for _ in range(30):
        i = rng.randrange(count)
        queries.append(near(rows[i], clusters[of[i]][1], 0.1))
    return rows, queries


def _literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{x:.6g}" for x in vector) + "]"


@pytest.fixture(scope="module")
def large():
    """(store, knowledge base id, queries): one knowledge base of ROWS chunks in a throwaway schema.
    Chunk `i` has the metadata `{"g": i % 100}`, so `{"g": "7"}` keeps 40 chunks."""
    url = make_url(DATABASE_URL)
    base = url.set(query={k: v for k, v in url.query.items() if k != "options"}).render_as_string(hide_password=False)
    schema = f"eap_test_kbsearch_{uuid.uuid4().hex[:8]}"
    eng = create_engine(create_migrated_schema(base, schema, public=True))
    rows, queries = _clustered(random.Random(16), ROWS)
    kb, documents = str(uuid.uuid4()), [str(uuid.uuid4()) for _ in range(DOCUMENTS)]
    try:
        with eng.begin() as conn:
            conn.execute(text("ALTER TABLE kb_chunks ALTER COLUMN content SET STORAGE PLAIN"))
            conn.execute(text(f"DROP INDEX {INDEX}"))  # built once after the rows: far quicker
            conn.execute(
                text(
                    "INSERT INTO knowledge_bases (id, tenant_id, name, embedding_model, dimensions, chunking)"
                    " VALUES (:kb, :t, 'large', :m, :d, '{}')"
                ),
                {"kb": kb, "t": TENANT, "m": MODEL_768, "d": DIMS},
            )
            conn.execute(
                text(
                    "INSERT INTO kb_documents (id, tenant_id, kb_id, document_key, title, mime_type, content,"
                    " content_hash, latest_version, active_version, status)"
                    " VALUES (:id, :t, :kb, :key, 't', 'text/markdown', 'x', 'h', 1, 1, 'ready')"
                ),
                [{"id": d, "t": TENANT, "kb": kb, "key": d} for d in documents],
            )
            with conn.connection.driver_connection.cursor() as cursor, cursor.copy(
                "COPY kb_chunks (tenant_id, kb_id, document_id, doc_version, generation, ordinal, title, content,"
                " embed_text, embed_text_hash, approx_tokens, metadata, dimensions, embedding) FROM STDIN"
            ) as copy:
                filler = "x" * 6000
                for i, vector in enumerate(rows):
                    copy.write_row((
                        TENANT, kb, documents[i % DOCUMENTS], 1, 1, i, "t", filler, "e", f"h{i}", 1,
                        '{"g": "%d"}' % (i % 100), DIMS, _literal(vector),
                    ))
            conn.execute(text(
                f"CREATE INDEX {INDEX} ON kb_chunks USING hnsw ((embedding::public.vector({DIMS}))"
                f" public.vector_cosine_ops) WITH (m = 16, ef_construction = 64) WHERE dimensions = {DIMS}"
            ))
        with eng.begin() as conn:
            conn.execute(text("ANALYZE kb_chunks"))
            conn.execute(text("ANALYZE kb_documents"))
        yield KnowledgeStore(eng), kb, queries
    finally:
        eng.dispose()
        drop_schema(base, schema)


def _plan(store_, kb, query, **kw) -> str:
    return store_.explain_search(TENANT, [kb], query, embedding_model=MODEL_768, top_k=10, disable_seqscan=False, **kw)


def _ids(hits) -> list[str]:
    return [h.chunk_id for h in hits]


def test_a_set_above_the_bound_uses_the_index_and_one_below_does_not(large, monkeypatch):
    store_, kb, queries = large
    monkeypatch.setenv(BOUND_ENV, BELOW_THE_SET)
    plan = _plan(store_, kb, queries[0])
    assert INDEX in plan, plan
    monkeypatch.setenv(BOUND_ENV, ABOVE_THE_SET)
    plan = _plan(store_, kb, queries[0])
    assert INDEX not in plan, plan


def test_the_index_query_estimates_the_chunks_it_can_return(large, monkeypatch):
    """The join on `knowledge_bases.active_generation` was estimated at 1/200 of the rows (a table of a
    few rows is never analyzed), which made a scan and sort look cheap. The generation is a constant now."""
    store_, kb, queries = large
    monkeypatch.setenv(BOUND_ENV, BELOW_THE_SET)
    lines = _plan(store_, kb, queries[0]).splitlines()
    under_limit = lines[next(i for i, line in enumerate(lines) if "->  Limit" in line) + 1 :]
    estimate = int(re.search(r" rows=(\d+) ", next(line for line in under_limit if "->" in line)).group(1))
    assert estimate > ROWS / 2, "\n".join(lines)


def test_the_index_finds_what_an_exact_search_finds(large, monkeypatch):
    store_, kb, queries = large
    found = total = 0
    for query in queries:
        monkeypatch.setenv(BOUND_ENV, ABOVE_THE_SET)
        exact = store_.search(TENANT, [kb], query, embedding_model=MODEL_768, top_k=10)
        monkeypatch.setenv(BOUND_ENV, BELOW_THE_SET)
        assert INDEX in _plan(store_, kb, query)
        ann = store_.search(TENANT, [kb], query, embedding_model=MODEL_768, top_k=10)
        # Equal distances (duplicates) count: any chunk as near as the tenth is a right answer.
        found += sum(h.distance <= exact[-1].distance + 1e-6 for h in ann)
        total += len(exact)
    assert found / total >= 0.95, f"recall {found / total:.3f}"


@pytest.mark.parametrize("bound", [BELOW_THE_SET, "40"])
def test_a_filter_that_keeps_few_chunks_is_searched_exactly(large, monkeypatch, bound):
    """The set the search can return decides, not the size of the knowledge base: through the index, a
    filter that keeps few chunks loses most of the nearest ones."""
    store_, kb, queries = large
    kept = {"g": "7"}  # 40 chunks
    monkeypatch.setenv(BOUND_ENV, bound)
    assert INDEX not in _plan(store_, kb, queries[0], metadata_filter=kept)
    hits = store_.search(TENANT, [kb], queries[0], embedding_model=MODEL_768, top_k=10, metadata_filter=kept)
    monkeypatch.setenv(BOUND_ENV, ABOVE_THE_SET)
    everything = store_.search(TENANT, [kb], queries[0], embedding_model=MODEL_768, top_k=10, metadata_filter=kept)
    assert len(hits) == 10 and _ids(hits) == _ids(everything)


def test_a_bound_of_0_never_searches_exactly_by_rule(large, monkeypatch):
    store_, kb, queries = large
    monkeypatch.setenv(BOUND_ENV, "0")
    assert INDEX in _plan(store_, kb, queries[0])


# ------------------------------------------------------------------------- generations


def _reindex(store_, tenant_id, kb, *, finalize=True, model=MODEL_768):
    """Copy the active generation's chunks to the next one and embed them (chunk i -> axis 10 + i)."""
    gen = store_.start_reindex(tenant_id, kb["id"], embedding_model=model, dimensions=DIMS)["pending_generation"]
    store_.copy_generation_chunks(tenant_id, kb["id"], gen)
    batch = store_.next_unembedded_batch(tenant_id, kb["id"], gen)
    store_.write_embeddings(
        tenant_id, kb["id"], gen, {c.id: vec(DIMS, 10 + c.ordinal) for c in batch}, embedding_model=model
    )
    if finalize:
        assert store_.finalize_reindex(tenant_id, kb["id"], gen, embedding_model=model).status == "switched"
    return gen


def _kb_with_two_chunks(store_, tenant_id, name):
    kb = make_kb(store_, tenant_id, name=name, model=MODEL_768, dims=DIMS)
    ingest(store_, tenant_id, kb, name, [f"{name} one", f"{name} two"], hot=[1, 2], dims=DIMS)
    return kb


@pytest.mark.parametrize("bound", ["0", ABOVE_THE_SET])  # the index query and the exact one
def test_several_knowledge_bases_each_keep_their_own_generation(store, tenant, monkeypatch, bound):  # noqa: F811
    """`a` is at generation 1 with a pending generation 2, `b` and `c` are at 2 and 3: a condition
    that paired a knowledge base with another's generation would return a's pending chunks."""
    monkeypatch.setenv(BOUND_ENV, bound)
    a, b, c = (_kb_with_two_chunks(store, tenant, name) for name in ("a", "b", "c"))
    _reindex(store, tenant, b)
    _reindex(store, tenant, c)
    _reindex(store, tenant, c)
    assert _reindex(store, tenant, a, finalize=False) == 2
    hits = store.search(tenant, [a["id"], b["id"], c["id"]], vec(DIMS, 1, 11), embedding_model=MODEL_768, top_k=20)
    assert sorted((h.document_key, h.generation, h.ordinal) for h in hits) == [
        ("a", 1, 0), ("a", 1, 1), ("b", 2, 0), ("b", 2, 1), ("c", 3, 0), ("c", 3, 1),
    ]


@pytest.mark.parametrize("new_model", [MODEL_768, "test:hash-other"])
def test_a_reindex_that_switches_during_a_search_leaves_one_snapshot(store, engine, tenant, new_model):  # noqa: F811
    kb = _kb_with_two_chunks(store, tenant, "a")
    gen = _reindex(store, tenant, kb, finalize=False, model=new_model)
    switched: list[str] = []

    def switch(conn, cursor, statement, parameters, context, executemany):
        # Right after the search has read the knowledge base, on another connection.
        if not switched and statement.startswith("SELECT id, embedding_model, dimensions"):
            switched.append(store.finalize_reindex(tenant, kb["id"], gen, embedding_model=new_model).status)

    searching = create_engine(engine.url)
    event.listen(searching, "after_cursor_execute", switch)
    try:
        during = KnowledgeStore(searching).search_snapshot(
            tenant, [kb["id"]], vec(DIMS, 1), embedding_model=MODEL_768, top_k=10
        )
    finally:
        searching.dispose()
    assert switched == ["switched"]
    assert [(h.generation, h.ordinal) for h in during.hits] == [(1, 0), (1, 1)] and during.moved == {}
    after = store.search_snapshot(tenant, [kb["id"]], vec(DIMS, 1), embedding_model=MODEL_768, top_k=10)
    if new_model == MODEL_768:
        assert [h.generation for h in after.hits] == [2, 2] and after.moved == {}
    else:
        assert after.hits == [] and after.moved == {kb["id"]: new_model}
