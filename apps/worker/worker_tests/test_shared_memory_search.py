"""The hidden `memory.search` tool run behind the recall API and `memory.recall` over MCP (docs/memory/shared-memory.md,
"External read access"): hybrid recall end to end through the in-process worker, and a run that keeps ids, never text."""

from __future__ import annotations

import json
import uuid

from sqlalchemy import text

from eap_run_store import RecordWriter, SharedMemoryStore
from eap_schemas.run_queue import run_queue_target
from eap_worker.models import hash_embedding
from worker_tests.conftest import APP_VERSION, event_rows, wait_terminal
from worker_tests.test_shared_memory_run import MODEL, make_store, sm_tenant  # noqa: F401 - fixture

QUERY = "what is the zebra protocol"
LEXICAL = "zebra quarantine protocol"
SEMANTIC = "unrelated wording entirely"


def _write(worker, tenant, store_id, content, embedding, **kw) -> str:
    return SharedMemoryStore(worker.engine).remember(
        tenant, store_id, content=content, embedding=embedding, embedding_model=MODEL,
        writer=RecordWriter("agent", "agent-1"), idempotency_key=uuid.uuid4().hex, **kw,
    ).record["id"]


def _search(worker, client, tenant, **args) -> tuple[uuid.UUID, dict]:
    run_id = uuid.uuid4()
    input_json = json.dumps(args, sort_keys=True, separators=(",", ":"))
    worker.run_store.create_tool_run(tenant, "memory.search", input_json, run_id)
    client.enqueue(
        {**run_queue_target(tenant), "workflow_name": "eap.tool_run", "workflow_id": str(run_id),
         "app_version": APP_VERSION},
        str(run_id), tenant, "memory.search", input_json,
    )
    return run_id, wait_terminal(worker.run_store, tenant, run_id, timeout=60)


def _stored(worker, tenant, run_id) -> str:
    with worker.engine.connect() as conn:
        row = conn.execute(text("SELECT input, output, error FROM runs WHERE tenant_id = :t AND id = :r"),
                           {"t": tenant, "r": str(run_id)}).one()
    return json.dumps([list(row), [(k, t, d) for _, k, t, d in event_rows(worker.engine, run_id)]], default=str)


def _embeddings(worker, run_id) -> list:
    return [d for _s, _k, t, d in event_rows(worker.engine, run_id) if t == "embedding"]


def test_recall_finds_a_lexical_only_and_a_semantic_only_match_and_the_run_keeps_no_text(worker, client, sm_tenant):  # noqa: F811
    store_id = make_store(worker, sm_tenant)
    near = hash_embedding(QUERY, 768)
    far = [-v for v in near]
    # Its words match; its vector is the farthest there is, behind more records than recall takes as candidates.
    lexical = _write(worker, sm_tenant, store_id, LEXICAL, far)
    semantic = _write(worker, sm_tenant, store_id, SEMANTIC, near)  # its vector matches; no word does
    for n in range(25):
        _write(worker, sm_tenant, store_id, f"filler {n}", hash_embedding(f"what is filler {n}", 768))

    run_id, row = _search(worker, client, sm_tenant, store_id=store_id, query=QUERY, k=2, subject=None)

    assert row["status"] == "completed", row["error"]
    out = json.loads(row["output"])
    hits = {h["record_id"]: h for h in out["hits"]}
    assert set(hits) == {lexical, semantic}
    assert hits[lexical]["matched"] == ["text"] and hits[semantic]["matched"] == ["semantic"]
    assert out["store_id"] == store_id
    stored = _stored(worker, sm_tenant, run_id)
    assert LEXICAL not in stored and SEMANTIC not in stored and "filler" not in stored
    assert len(_embeddings(worker, run_id)) == 1  # the query's cost is on the run


def test_recall_narrows_to_a_subject_and_embeds_nothing_when_nothing_could_match(worker, client, sm_tenant):  # noqa: F811
    store_id = make_store(worker, sm_tenant)
    mine = _write(worker, sm_tenant, store_id, "prefers tea", hash_embedding("tea", 768), subject="customer:1")
    _write(worker, sm_tenant, store_id, "prefers tea too", hash_embedding("tea", 768), subject="customer:2")

    _, row = _search(worker, client, sm_tenant, store_id=store_id, query="tea", k=5, subject="customer:1")
    assert [h["record_id"] for h in json.loads(row["output"])["hits"]] == [mine]
    run_id, row = _search(worker, client, sm_tenant, store_id=store_id, query="tea", k=5, subject="customer:9")
    assert json.loads(row["output"])["hits"] == [] and _embeddings(worker, run_id) == []


def test_recall_of_a_store_that_is_gone_fails_the_run(worker, client, sm_tenant):  # noqa: F811
    store_id = make_store(worker, sm_tenant)
    SharedMemoryStore(worker.engine).archive(sm_tenant, store_id)
    run_id, row = _search(worker, client, sm_tenant, store_id=store_id, query="x", k=5, subject=None)
    assert row["status"] == "failed" and row["error"]
    assert _embeddings(worker, run_id) == []
