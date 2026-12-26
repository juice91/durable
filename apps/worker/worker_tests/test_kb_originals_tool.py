"""The workflow step `kb.originals.move`: one bounded batch of the move, its cursor, its scope, its refusals and
what it does when one document, or the whole store, fails. Postgres and an fs blob store."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from eap_run_store.kb_sources import ConnectionStore, EntityStore, SourceStore
from eap_worker import attachments, kb_originals_move, kb_originals_tool
from worker_tests.kb_ingest_helpers import create_kb
from worker_tests.test_kb_originals import blobs, kb_tenant, put, row, store  # noqa: F401 - fixtures

OUTPUT_FIELDS = {
    "moved", "already_moved", "busy", "changed", "failed", "remaining", "bytes_freed", "bytes_stored", "next_after",
}


def call(tenant, **kwargs):
    ctx = SimpleNamespace(deps=SimpleNamespace(tenant_id=tenant, run_id=str(uuid.uuid4())))
    return asyncio.run(kb_originals_tool.kb_originals_move(ctx, **kwargs))


def documents(store, tenant, kb_id, count, *, prefix="doc"):
    """`count` settled documents whose originals are in the column, by key."""
    made = {}
    for i in range(count):
        key = f"{prefix}{i}.md"
        document, _ = put(store, tenant, kb_id, f"# {key}\n".encode(), key=key, moved=False)
        finish(store, tenant, document["id"])
        made[key] = document["id"]
    return made


def finish(store, tenant, document_id):
    """As if its ingest ended: a document no run is working on."""
    from sqlalchemy import text

    with store.engine.begin() as conn:
        conn.execute(text("UPDATE kb_documents SET status = 'ready', active_version = latest_version"
                          " WHERE tenant_id = :t AND id = :d"), {"t": tenant, "d": document_id})


def inline(worker, tenant, keys):
    return [k for k in keys if row(worker.engine, tenant, k)["content"] is not None]


def test_the_batch_is_bounded_and_the_cursor_walks_the_knowledge_base(worker, store, kb_tenant, blobs):
    kb_id, other = create_kb(store, kb_tenant), create_kb(store, kb_tenant)
    made = documents(store, kb_tenant, kb_id, 5)
    documents(store, kb_tenant, other, 1, prefix="other")

    first = call(kb_tenant, knowledge_base_id=kb_id, max_documents=2)
    assert set(first) == OUTPUT_FIELDS
    assert first["moved"] == 2 and first["already_moved"] == 0 and first["remaining"] == 3
    assert first["bytes_freed"] > 0 and first["bytes_stored"] > 0 and first["next_after"]
    second = call(kb_tenant, knowledge_base_id=kb_id, max_documents=2, after=first["next_after"])
    assert second["moved"] == 2 and second["already_moved"] == 2 and second["remaining"] == 1
    last = call(kb_tenant, knowledge_base_id=kb_id, max_documents=2, after=second["next_after"])
    assert last["moved"] == 1 and last["remaining"] == 0 and last["next_after"] is None

    assert inline(worker, kb_tenant, made) == []
    assert inline(worker, kb_tenant, ["other0.md"]) == ["other0.md"]  # another knowledge base is not touched
    again = call(kb_tenant, knowledge_base_id=kb_id)
    assert again["moved"] == 0 and again["already_moved"] == 5 and again["next_after"] is None


def test_the_output_holds_counts_and_a_cursor_only(store, kb_tenant, blobs):
    kb_id = create_kb(store, kb_tenant)
    documents(store, kb_tenant, kb_id, 2, prefix="secret-name")
    result = call(kb_tenant, knowledge_base_id=kb_id, max_documents=1)
    assert all(isinstance(v, int) for k, v in result.items() if k != "next_after")
    uuid.UUID(result["next_after"])
    assert "secret-name" not in json.dumps(result)


def test_an_exact_batch_ends_the_walk(store, kb_tenant, blobs):
    kb_id = create_kb(store, kb_tenant)
    documents(store, kb_tenant, kb_id, 2)
    assert call(kb_tenant, knowledge_base_id=kb_id, max_documents=2)["next_after"] is None


def test_the_time_budget_ends_a_call_early_with_a_cursor(store, kb_tenant, blobs, monkeypatch):
    kb_id = create_kb(store, kb_tenant)
    documents(store, kb_tenant, kb_id, 3)
    monkeypatch.setattr(kb_originals_tool, "TIME_BUDGET_SECONDS", 0.0)
    result = call(kb_tenant, knowledge_base_id=kb_id)
    assert result["moved"] == 1 and result["remaining"] == 2 and result["next_after"]


def test_a_busy_document_is_counted_and_passed(store, kb_tenant, blobs):
    kb_id = create_kb(store, kb_tenant)
    documents(store, kb_tenant, kb_id, 1)
    put(store, kb_tenant, kb_id, b"# queued\n", key="queued.md", moved=False)  # its ingest has not finished
    result = call(kb_tenant, knowledge_base_id=kb_id)
    assert result["moved"] == 1 and result["busy"] == 1 and result["remaining"] == 1
    assert result["next_after"] is None


def test_document_ids_and_source_narrow_the_scope(worker, store, kb_tenant, blobs):
    kb_id = create_kb(store, kb_tenant)
    made = documents(store, kb_tenant, kb_id, 4)

    only = call(kb_tenant, knowledge_base_id=kb_id, document_ids=[made["doc0.md"], str(uuid.uuid4())])
    assert only["moved"] == 1 and only["remaining"] == 0
    assert inline(worker, kb_tenant, made) == ["doc1.md", "doc2.md", "doc3.md"]

    connection = ConnectionStore(worker.engine).create(
        kb_tenant, name="gh", kind="api_token", base_url="https://api.example.com", config={}, credential_refs={},
        service="custom",
    )
    source = SourceStore(worker.engine).create(
        kb_tenant, knowledge_base_id=kb_id, connection_id=connection.id, name="parts", kind="product_catalog",
        provider="fake", config={},
    )
    entities = EntityStore(worker.engine)
    for part, key in (("A1", "doc1.md"), ("A2", "doc1.md"), ("A3", "doc2.md")):  # two parts share a document
        entity = entities.upsert_entity(kb_tenant, source.id, entity_type="product", canonical_name=part)
        entities.upsert_document(kb_tenant, entity.id, document_key=key, relationship="datasheet",
                                 source_url=f"https://parts.example.com/{key}")
        entities.mark_document_queued(kb_tenant, entity.id, key, content_hash="0" * 64, kb_document_id=made[key])

    result = call(kb_tenant, knowledge_base_id=kb_id, source_id=source.id)
    assert result["moved"] == 2 and result["remaining"] == 0
    assert inline(worker, kb_tenant, made) == ["doc3.md"]


def test_refusals_have_stable_codes(store, kb_tenant, blobs, monkeypatch):
    kb_id = create_kb(store, kb_tenant)
    documents(store, kb_tenant, kb_id, 1)
    code = lambda **kwargs: call(kb_tenant, **kwargs)["error"]["code"]  # noqa: E731
    assert code(knowledge_base_id=str(uuid.uuid4())) == "knowledge_base_not_found"
    assert code(knowledge_base_id=kb_id, source_id=str(uuid.uuid4())) == "source_not_found"
    assert call("t_someone_else", knowledge_base_id=kb_id)["error"]["code"] == "knowledge_base_not_found"
    monkeypatch.delenv("EAP_BLOB_BACKEND")
    assert code(knowledge_base_id=kb_id) == "blob_backend_not_set"
    assert row(store.engine, kb_tenant, "doc0.md")["content"] is not None


class _Refusing:
    """A blob store whose writes fail for the chosen data, or all of them."""

    def __init__(self, inner, refuse):
        self.inner, self.refuse, self.puts = inner, refuse, 0

    async def put(self, key, chunks, size, media_type):
        self.puts += 1
        data = bytearray()
        async for part in chunks:
            data += part
        if self.refuse(bytes(data)):
            raise OSError("store says no")

        async def once():
            yield bytes(data)

        return await self.inner.put(key, once(), size, media_type)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_one_failing_document_counts_and_does_not_fail_the_step(worker, store, kb_tenant, blobs, monkeypatch):
    kb_id = create_kb(store, kb_tenant)
    made = documents(store, kb_tenant, kb_id, 3)
    refusing = _Refusing(blobs, lambda data: b"doc1.md" in data)
    monkeypatch.setattr(attachments, "_store", refusing)
    monkeypatch.setattr(kb_originals_tool, "RETRY_BACKOFF_SECONDS", 0.0)
    result = call(kb_tenant, knowledge_base_id=kb_id)
    assert result["moved"] == 2 and result["failed"] == 1 and result["remaining"] == 1
    assert inline(worker, kb_tenant, made) == ["doc1.md"]
    assert refusing.puts == 2 + 3  # the failing one was tried three times


def test_a_store_that_does_not_answer_fails_the_step_without_walking_every_document(
    worker, store, kb_tenant, blobs, monkeypatch,
):
    kb_id = create_kb(store, kb_tenant)
    made = documents(store, kb_tenant, kb_id, 6)
    refusing = _Refusing(blobs, lambda data: True)
    monkeypatch.setattr(attachments, "_store", refusing)
    monkeypatch.setattr(kb_originals_tool, "RETRY_BACKOFF_SECONDS", 0.0)
    result = call(kb_tenant, knowledge_base_id=kb_id)
    assert result["error"]["code"] == "original_unavailable"
    assert "store says no" not in result["error"]["message"]
    assert refusing.puts == kb_originals_move.STORE_FAILURES_IN_A_ROW * 3
    assert len(inline(worker, kb_tenant, made)) == 6


def test_a_single_document_call_against_a_dead_store_fails_too(store, kb_tenant, blobs, monkeypatch):
    kb_id = create_kb(store, kb_tenant)
    documents(store, kb_tenant, kb_id, 1)
    monkeypatch.setattr(attachments, "_store", _Refusing(blobs, lambda data: True))
    monkeypatch.setattr(kb_originals_tool, "RETRY_BACKOFF_SECONDS", 0.0)
    assert call(kb_tenant, knowledge_base_id=kb_id)["error"]["code"] == "original_unavailable"
