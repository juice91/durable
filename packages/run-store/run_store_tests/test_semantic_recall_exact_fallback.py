"""MemoryStore.search_recall: recall is complete for a small scope even when the shared HNSW index
cannot deliver it (the exact-search fallback).

Two ways the index under-fills, both caused by other tenants' rows:

- identical vectors (the same short message embeds the same for everyone) build a graph in which
  later rows are unreachable, whatever the scan limits;
- many nearer rows exhaust `hnsw.max_scan_tuples` before the caller's rows are reached.

Each test owns a throwaway schema, so the graph and the plan depend on its rows only."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

from eap_db.testing import SCHEMA_ENV, create_migrated_schema, drop_schema
from eap_run_store import MemoryStore, RunStore, TurnText
from eap_run_store import memory as memory_module
from eap_run_store.knowledge import vector_literal

from .conftest import DATABASE_URL
from .test_knowledge_store import vec
from .test_memory_store import add_turn, conversation

pytestmark = pytest.mark.skipif(
    not os.environ.get(SCHEMA_ENV), reason="needs the eap_db pytest plugin's migrated schema (dev Postgres)"
)

DIMS = 768
MODEL = "test:hash768"


def _force_index(dbapi_connection, _record):
    # On a table this small the planner would rather read the scope's rows by a btree and sort them
    # (exact anyway). A large shared table makes it walk the HNSW index; penalising explicit sorts
    # and sequential scans (this throwaway engine only) gives that plan here.
    with dbapi_connection.cursor() as cur:
        cur.execute("SET enable_sort = off")
        cur.execute("SET enable_seqscan = off")
    dbapi_connection.commit()


@pytest.fixture
def stores():
    url = make_url(DATABASE_URL)
    base = url.set(query={k: v for k, v in url.query.items() if k != "options"}).render_as_string(hide_password=False)
    schema = f"eap_test_recallplan_{uuid.uuid4().hex[:8]}"
    engine = create_engine(create_migrated_schema(base, schema, public=True))
    event.listen(engine, "connect", _force_index)
    try:
        yield MemoryStore(engine), RunStore(engine)
    finally:
        engine.dispose()
        drop_schema(base, schema)


def _crowd(runs, tenant, agent, vectors):
    """One indexed row per vector in a conversation of `tenant`, inserted in one statement per table."""
    conv = conversation(runs, tenant, agent, resource="crowd")
    ids = [{"run": str(uuid.uuid4()), "n": n, "v": vector_literal(v)} for n, v in enumerate(vectors, start=1)]
    with runs.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO runs (id, tenant_id, kind, agent_id, agent_version, status, input, output, messages,"
                " conversation_id, turn, created_at, updated_at)"
                " VALUES (:run, :t, 'agent', :a, 1, 'completed', '', '', '[]'::jsonb, :c, :n, now(), now())"
            ),
            [{**row, "t": tenant, "a": agent, "c": conv} for row in ids],
        )
        conn.execute(
            text(
                "INSERT INTO message_embeddings (tenant_id, agent_id, resource_id, conversation_id, turn, run_id,"
                " role, text, embedding_model, dimensions, embedding)"
                f" VALUES (:t, :a, 'crowd', :c, :n, :run, 'user', 'x', :m, {DIMS}, CAST(:v AS public.vector))"
            ),
            [{**row, "t": tenant, "a": agent, "c": conv, "m": MODEL} for row in ids],
        )


def _own_turns(store, runs, tenant, agent, vectors):
    """Our conversation of resource `ana` (one user message per vector) and the current one."""
    conv = conversation(runs, tenant, agent, resource="ana")
    for n, v in enumerate(vectors, start=1):
        run = add_turn(runs.engine, tenant, agent, conv, n)
        store.index_turn(tenant, agent, conv, run, [TurnText("user", f"mine {n}", v)], embedding_model=MODEL)
    return conv, conversation(runs, tenant, agent, resource="ana")


def _analyze(store):
    with store.engine.begin() as conn:
        conn.execute(text("ANALYZE message_embeddings"))


def _search(store, tenant, agent, current, query, **kw):
    kw.setdefault("top_k", 10)
    plan = store.explain_search_recall(
        tenant, agent, current, query, embedding_model=MODEL, disable_seqscan=False, **kw
    )
    assert f"ix_message_embeddings_embedding_{DIMS}" in plan, plan  # precondition: the ANN query walks the index
    return store.search_recall(tenant, agent, current, query, embedding_model=MODEL, **kw)


@pytest.fixture
def twins(stores):
    """Another tenant stored 600 copies each of two vectors; then we store the same two."""
    store, runs = stores
    ours, foreign, agent = f"rec_t_{uuid.uuid4().hex[:8]}", f"rec_f_{uuid.uuid4().hex[:8]}", str(uuid.uuid4())
    _crowd(runs, foreign, agent, [vec(DIMS, 3)] * 600 + [vec(DIMS, 3, 4)] * 600)
    conv, current = _own_turns(store, runs, ours, agent, [vec(DIMS, 3), vec(DIMS, 3, 4)])
    _analyze(store)
    return store, ours, agent, conv, current


def test_rows_unreachable_behind_identical_vectors_are_still_recalled(twins, monkeypatch):
    store, tenant, agent, conv, current = twins
    with monkeypatch.context() as off:  # precondition: the index alone loses rows, at any scan limit
        off.setattr(memory_module, "EXACT_RECALL_MAX_ROWS", 0)
        off.setattr(memory_module, "HNSW_MAX_SCAN_TUPLES", 10_000_000)
        assert len(_search(store, tenant, agent, current, vec(DIMS, 3))) < 2
    hits = _search(store, tenant, agent, current, vec(DIMS, 3))
    assert [(h.conversation_id, h.turn) for h in hits] == [(conv, 1), (conv, 2)]
    assert [h.turn for h in _search(store, tenant, agent, current, vec(DIMS, 3), min_score=0.9)] == [1]


def test_the_exact_fallback_keeps_scope_model_and_exclusions(twins):
    store, tenant, agent, conv, current = twins
    assert [h.turn for h in _search(store, tenant, agent, conv, vec(DIMS, 3), exclude_turns=[1])] == [2]
    assert _search(store, tenant, agent, current, vec(DIMS, 3), scope="conversation") == []
    assert _search(store, "rec_nobody", agent, conversation(RunStore(store.engine), "rec_nobody", agent), vec(DIMS, 3)) == []
    assert store.search_recall(tenant, agent, current, vec(DIMS, 3), embedding_model="test:other", top_k=10) == []


def test_a_small_scope_fills_top_k_behind_nearer_foreign_rows(stores, monkeypatch):
    store, runs = stores
    ours, foreign, agent = f"rec_t_{uuid.uuid4().hex[:8]}", f"rec_f_{uuid.uuid4().hex[:8]}", str(uuid.uuid4())
    _crowd(runs, foreign, agent, [vec(DIMS, 1, 2 + (i % 500), noise=0.0) for i in range(3000)])
    conv, current = _own_turns(store, runs, ours, agent, [vec(DIMS, 600 + i, 700 + i) for i in range(8)])
    _analyze(store)
    # A low scan cap stands in for a shared index far larger than this test can build.
    monkeypatch.setattr(memory_module, "HNSW_MAX_SCAN_TUPLES", 200)
    with monkeypatch.context() as off:  # a scope above the limit keeps the ANN result as it is
        off.setattr(memory_module, "EXACT_RECALL_MAX_ROWS", 7)
        assert len(_search(store, ours, agent, current, vec(DIMS, 1), top_k=5)) < 5
    hits = _search(store, ours, agent, current, vec(DIMS, 1), top_k=5)
    assert len(hits) == 5 and {h.conversation_id for h in hits} == {conv}
    assert [h.distance for h in hits] == sorted(h.distance for h in hits)
