"""Knowledge base originals in the blob store, seen by the worker: the real ingest workflow reading old rows
(content in the column) and moved ones (a blob), the move command, the retention sweep, and what happens when the
store fails. Postgres, the extraction sandbox and an fs blob store."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import sys
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import text

from eap_blob_store import FsBlobStore
from eap_run_store import KnowledgeStore, kb_originals
from eap_schemas.knowledge import original_blob_key
from eap_worker import attachments, kb_original_sweep, kb_originals_move
from worker_tests.conftest import APP_VERSION, wait_terminal
from worker_tests.kb_ingest_helpers import cleanup_knowledge, create_kb, enqueue_kb_ingest, markdown_doc
from worker_tests.kb_original_helpers import move_document
from worker_tests.test_kb_extract_chunk import chunk_rows, split_input

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "packages" / "knowledge"))
from knowledge_tests.pdf_fixtures import body_lines, build_pdf  # noqa: E402

PDF = build_pdf([body_lines(12)])
MARKDOWN = markdown_doc(3)


@pytest.fixture
def kb_tenant(tenant, worker) -> Iterator[str]:
    yield tenant
    cleanup_knowledge(worker.engine, tenant)
    with worker.engine.begin() as conn:
        conn.execute(text("DELETE FROM kb_original_blobs WHERE tenant_id = :t"), {"t": tenant})


@pytest.fixture
def store(worker) -> KnowledgeStore:
    return KnowledgeStore(worker.engine)


@pytest.fixture
def blobs(worker, tmp_path, monkeypatch) -> FsBlobStore:
    """The worker's blob store, in a directory this test can look into."""
    store = FsBlobStore(tmp_path / "blobs")
    monkeypatch.setattr(attachments, "_store", store)
    monkeypatch.setenv("EAP_BLOB_BACKEND", "fs")
    return store


def put(store, tenant, kb_id, data: bytes, *, key: str, moved: bool):
    """A stored version as an upload or a sync writes it, then moved to the blob store when `moved`."""
    binary = key.endswith(".pdf")
    content = base64.b64encode(data).decode() if binary else data.decode()
    run_id = uuid.uuid4()
    result = store.put_document(
        tenant, kb_id, document_key=key, title=key, content=content, run_id=str(run_id),
        mime_type="application/pdf" if binary else "text/markdown",
        content_sha256=hashlib.sha256(data).hexdigest() if binary else None,
    )
    if moved:
        move_document(store, tenant, result.document["id"])
    return result.document, run_id


def run_ingest(client, worker, tenant, kb_id, document, run_id):
    enqueue_kb_ingest(client, worker.run_store, tenant_id=tenant, kb_id=kb_id, run_id=run_id,
                      input_json=split_input(document["id"], document["latest_version"]), app_version=APP_VERSION)
    return wait_terminal(worker.run_store, tenant, run_id, timeout=120)


def row(engine, tenant, key):
    with engine.connect() as conn:
        return conn.execute(text(
            "SELECT id, content, content_hash, original_key, original_size, original_sha256, updated_at, status, error"
            " FROM kb_documents WHERE tenant_id = :t AND document_key = :k"), {"t": tenant, "k": key}).mappings().one()


def document_of(store, tenant, kb_id, key):
    return store.get_document(tenant, kb_id, key)


@pytest.mark.parametrize("moved", [False, True], ids=["column", "blob"])
@pytest.mark.parametrize("key,data", [("a.md", MARKDOWN.encode()), ("a.pdf", PDF)], ids=["markdown", "pdf"])
def test_ingest_and_re_extraction_read_the_original_wherever_it_is(
    client, worker, store, kb_tenant, blobs, key, data, moved,
):
    kb_id = create_kb(store, kb_tenant)
    document, run_id = put(store, kb_tenant, kb_id, data, key=key, moved=moved)
    assert (row(worker.engine, kb_tenant, key)["content"] is None) is moved
    run = run_ingest(client, worker, kb_tenant, kb_id, document, run_id)
    assert run["status"] == "completed", run["error"]
    first = [r["content"] for r in chunk_rows(worker.engine, kb_tenant, document["id"])]
    assert first

    again = uuid.uuid4()
    bumped = store.new_document_version(kb_tenant, kb_id, key, run_id=str(again))
    run = run_ingest(client, worker, kb_tenant, kb_id, bumped, again)
    assert run["status"] == "completed", run["error"]
    with worker.engine.connect() as conn:
        second = conn.execute(text(
            "SELECT content FROM kb_chunks WHERE tenant_id = :t AND document_id = :d ORDER BY ordinal"),
            {"t": kb_tenant, "d": document["id"]}).scalars().all()
    assert second == first


def test_a_missing_original_fails_the_run_with_a_stable_code_and_delete_and_upload_repairs_it(
    client, worker, store, kb_tenant, blobs,
):
    kb_id = create_kb(store, kb_tenant)
    document, run_id = put(store, kb_tenant, kb_id, PDF, key="a.pdf", moved=True)
    (blobs.root / row(worker.engine, kb_tenant, "a.pdf")["original_key"]).unlink()
    run = run_ingest(client, worker, kb_tenant, kb_id, document, run_id)
    assert run["status"] == "failed" and run["error"].startswith("OriginalMissing"), run["error"]
    failed = row(worker.engine, kb_tenant, "a.pdf")
    assert failed["status"] == "failed" and failed["error"].startswith("original_missing")
    assert str(blobs.root) not in run["error"] + failed["error"]

    store.delete_document(kb_tenant, kb_id, "a.pdf")
    document, run_id = put(store, kb_tenant, kb_id, PDF, key="a.pdf", moved=False)
    run = run_ingest(client, worker, kb_tenant, kb_id, document, run_id)
    assert run["status"] == "completed", run["error"]


def test_a_store_that_stays_down_fails_the_run_original_unavailable(
    client, worker, store, kb_tenant, blobs, monkeypatch,
):
    kb_id = create_kb(store, kb_tenant)
    document, run_id = put(store, kb_tenant, kb_id, MARKDOWN.encode(), key="a.md", moved=True)
    calls = []

    class Down(FsBlobStore):
        def open(self, key):
            calls.append(key)
            raise OSError("endpoint https://secret.example.com refused")

    monkeypatch.setattr(attachments, "_store", Down(blobs.root))
    run = run_ingest(client, worker, kb_tenant, kb_id, document, run_id)
    assert run["status"] == "failed" and run["error"].startswith("OriginalUnavailable"), run["error"]
    assert row(worker.engine, kb_tenant, "a.md")["error"].startswith("original_unavailable")
    assert "example.com" not in run["error"] and len(calls) > 1  # retried first


# ------------------------------------------------------------------------------------ the move


def move(worker, tenant, *args):
    return kb_originals_move.main(["--tenant", tenant, *args], engine=worker.engine)


def test_the_move_counts_without_apply_then_moves_and_a_second_run_finds_nothing(
    worker, store, kb_tenant, blobs, capsys,
):
    kb_id = create_kb(store, kb_tenant)
    put(store, kb_tenant, kb_id, PDF, key="a.pdf", moved=False)
    put(store, kb_tenant, kb_id, MARKDOWN.encode(), key="b.md", moved=False)
    ready(worker.engine, kb_tenant)
    before = {k: row(worker.engine, kb_tenant, k) for k in ("a.pdf", "b.md")}
    in_column = len(base64.b64encode(PDF)) + len(MARKDOWN.encode())

    assert move(worker, kb_tenant) == 0
    out = capsys.readouterr().out
    assert "documents: 2" in out and f"bytes to free: {in_column}" in out and "add --apply" in out
    assert "UART" not in out and "a.pdf" not in out
    assert {k: row(worker.engine, kb_tenant, k)["content"] for k in before} == {
        k: v["content"] for k, v in before.items()}
    assert not blobs.root.exists()

    assert move(worker, kb_tenant, "--apply") == 0
    out = capsys.readouterr().out
    assert "moved: 2" in out and f"bytes freed: {in_column}" in out
    assert f"bytes stored: {len(PDF) + len(MARKDOWN.encode())}" in out
    for key, data in (("a.pdf", PDF), ("b.md", MARKDOWN.encode())):
        after = row(worker.engine, kb_tenant, key)
        assert after["content"] is None and after["updated_at"] == before[key]["updated_at"]
        assert after["content_hash"] == before[key]["content_hash"]
        assert after["original_sha256"] == hashlib.sha256(data).hexdigest()
        assert (blobs.root / after["original_key"]).read_bytes() == data

    assert move(worker, kb_tenant, "--apply") == 0
    assert "documents: 0" in capsys.readouterr().out


def ready(engine, tenant):
    with engine.begin() as conn:
        conn.execute(text(
            "UPDATE kb_documents SET status = 'ready', active_version = latest_version, last_run_id = NULL"
            " WHERE tenant_id = :t"), {"t": tenant})


def test_a_read_back_that_differs_keeps_the_column_and_exits_non_zero(
    worker, store, kb_tenant, blobs, monkeypatch, capsys,
):
    class Corrupting(FsBlobStore):
        async def put(self, key, chunks, size, media_type):
            await super().put(key, chunks, size, media_type)
            path = self.root / key
            path.write_bytes(b"\x00" * path.stat().st_size)

    monkeypatch.setattr(attachments, "_store", Corrupting(blobs.root))
    kb_id = create_kb(store, kb_tenant)
    put(store, kb_tenant, kb_id, MARKDOWN.encode(), key="b.md", moved=False)
    ready(worker.engine, kb_tenant)
    assert move(worker, kb_tenant, "--apply") == 1
    assert "failed the check: 1" in capsys.readouterr().out
    after = row(worker.engine, kb_tenant, "b.md")
    assert after["content"] == MARKDOWN and after["original_key"] is None


def test_binary_content_that_is_not_the_base64_of_its_bytes_stays(worker, store, kb_tenant, blobs, capsys):
    kb_id = create_kb(store, kb_tenant)
    store.put_document(kb_tenant, kb_id, document_key="odd.pdf", title="odd", content="not base64!",
                       mime_type="application/pdf", content_sha256="0" * 64)
    ready(worker.engine, kb_tenant)
    assert move(worker, kb_tenant, "--apply") == 1
    assert row(worker.engine, kb_tenant, "odd.pdf")["content"] == "not base64!"


def test_a_document_changed_between_the_read_and_the_update_is_left_for_the_next_run(
    worker, store, kb_tenant, blobs, monkeypatch, capsys,
):
    kb_id = create_kb(store, kb_tenant)
    put(store, kb_tenant, kb_id, MARKDOWN.encode(), key="b.md", moved=False)
    ready(worker.engine, kb_tenant)
    real = kb_originals_move.read_original

    def change_then_read(*args):
        with worker.engine.begin() as conn:
            conn.execute(text("UPDATE kb_documents SET content = 'newer' WHERE tenant_id = :t"), {"t": kb_tenant})
        return real(*args)

    monkeypatch.setattr(kb_originals_move, "read_original", change_then_read)
    assert move(worker, kb_tenant, "--apply") == 0
    assert "changed meanwhile: 1" in capsys.readouterr().out
    assert row(worker.engine, kb_tenant, "b.md")["content"] == "newer"


def test_the_move_skips_a_document_an_ingest_is_working_on(worker, store, kb_tenant, blobs, capsys):
    kb_id = create_kb(store, kb_tenant)
    document, run_id = put(store, kb_tenant, kb_id, MARKDOWN.encode(), key="b.md", moved=False)
    worker.run_store.create_kb_ingest_run(kb_tenant, kb_id, split_input(document["id"], 1), run_id)
    assert move(worker, kb_tenant, "--apply") == 0
    assert "skipped, an ingest is working: 1" in capsys.readouterr().out
    assert row(worker.engine, kb_tenant, "b.md")["content"] == MARKDOWN


def test_a_moved_document_re_uploaded_by_the_previous_release_is_read_and_moved_again(
    client, worker, store, kb_tenant, blobs, capsys,
):
    kb_id = create_kb(store, kb_tenant)
    put(store, kb_tenant, kb_id, b"# Old\n\nthe old bytes\n", key="b.md", moved=True)
    old_key = row(worker.engine, kb_tenant, "b.md")["original_key"]
    run_id = uuid.uuid4()
    with worker.engine.begin() as conn:  # the old code writes content and knows nothing of the key
        conn.execute(text(
            "UPDATE kb_documents SET content = :c, content_hash = :h, latest_version = 2, last_run_id = :r"
            " WHERE tenant_id = :t"),
            {"c": MARKDOWN, "h": hashlib.sha256(MARKDOWN.encode()).hexdigest(), "r": str(run_id), "t": kb_tenant})
    document = document_of(store, kb_tenant, kb_id, "b.md")
    run = run_ingest(client, worker, kb_tenant, kb_id, document, run_id)
    assert run["status"] == "completed", run["error"]
    chunks = " ".join(r["content"] for r in chunk_rows(worker.engine, kb_tenant, document["id"]))
    assert "handbook" in chunks and "old bytes" not in chunks

    assert move(worker, kb_tenant, "--apply") == 0
    moved = row(worker.engine, kb_tenant, "b.md")
    assert moved["content"] is None and moved["original_key"] != old_key
    assert (blobs.root / moved["original_key"]).read_bytes() == MARKDOWN.encode()


def test_apply_refuses_without_a_chosen_blob_backend(worker, kb_tenant, monkeypatch, capsys):
    monkeypatch.delenv("EAP_BLOB_BACKEND", raising=False)
    assert move(worker, kb_tenant, "--apply") == 2
    assert "EAP_BLOB_BACKEND" in capsys.readouterr().err


@pytest.mark.parametrize("moved_before", [False, True], ids=["first move", "moved before"])
def test_a_sync_that_writes_while_the_move_runs_keeps_its_new_bytes(
    worker, store, kb_tenant, blobs, monkeypatch, capsys, moved_before,
):
    kb_id = create_kb(store, kb_tenant)
    put(store, kb_tenant, kb_id, b"first\n", key="b.md", moved=moved_before)
    put(store, kb_tenant, kb_id, MARKDOWN.encode(), key="b.md", moved=False)
    ready(worker.engine, kb_tenant)
    real = kb_originals_move.read_original

    def write_then_read(*args):
        put(store, kb_tenant, kb_id, b"newest\n", key="b.md", moved=False)
        return real(*args)

    monkeypatch.setattr(kb_originals_move, "read_original", write_then_read)
    assert move(worker, kb_tenant, "--apply") == 0
    assert "changed meanwhile: 1" in capsys.readouterr().out
    after = row(worker.engine, kb_tenant, "b.md")
    assert after["content"] == "newest\n" and after["original_key"] is None


def test_new_content_for_a_moved_document_goes_in_the_column_and_is_moved_later(
    worker, store, kb_tenant, blobs, capsys,
):
    kb_id = create_kb(store, kb_tenant)
    put(store, kb_tenant, kb_id, b"first\n", key="b.md", moved=True)
    old_key = row(worker.engine, kb_tenant, "b.md")["original_key"]
    put(store, kb_tenant, kb_id, b"second\n", key="b.md", moved=False)
    after = row(worker.engine, kb_tenant, "b.md")
    assert after["content"] == "second\n"
    assert (after["original_key"], after["original_size"], after["original_sha256"]) == (None, None, None)

    now = datetime.now(timezone.utc)
    kb_original_sweep.sweep_once(worker.engine, days=30, scheduled_at=now)
    assert (blobs.root / old_key).exists()  # kept for the retention
    kb_original_sweep.sweep_once(worker.engine, days=30, scheduled_at=now + timedelta(days=31))
    assert not (blobs.root / old_key).exists()

    ready(worker.engine, kb_tenant)
    assert move(worker, kb_tenant, "--apply") == 0
    moved = row(worker.engine, kb_tenant, "b.md")
    assert moved["content"] is None and (blobs.root / moved["original_key"]).read_bytes() == b"second\n"


# ------------------------------------------------------------------------------------ the sweep


def test_the_sweep_deletes_only_blobs_unnamed_for_longer_than_the_retention(worker, store, kb_tenant, blobs):
    kb_id = create_kb(store, kb_tenant)
    put(store, kb_tenant, kb_id, b"keep me", key="keep.md", moved=True)
    put(store, kb_tenant, kb_id, b"delete me", key="gone.md", moved=True)
    keys = {k: original_blob_key(kb_tenant, kb_id, hashlib.sha256(d).hexdigest())
            for k, d in (("keep", b"keep me"), ("gone", b"delete me"))}
    store.delete_document(kb_tenant, kb_id, "gone.md")
    now = datetime.now(timezone.utc)
    kb_original_sweep.sweep_once(worker.engine, days=30, scheduled_at=now)
    assert (blobs.root / keys["gone"]).exists()
    kb_original_sweep.sweep_once(worker.engine, days=30, scheduled_at=now + timedelta(days=29))
    assert (blobs.root / keys["gone"]).exists()
    result = kb_original_sweep.sweep_once(worker.engine, days=30, scheduled_at=now + timedelta(days=31))
    assert result["deleted"] >= 1 and result["failures"] == 0
    assert not (blobs.root / keys["gone"]).exists() and (blobs.root / keys["keep"]).exists()


def test_one_blob_that_cannot_be_deleted_does_not_stop_the_others(worker, store, kb_tenant, blobs, monkeypatch):
    kb_id = create_kb(store, kb_tenant)
    for name in ("one", "two", "three"):
        put(store, kb_tenant, kb_id, name.encode(), key=f"{name}.md", moved=True)
    keys = {n: original_blob_key(kb_tenant, kb_id, hashlib.sha256(n.encode()).hexdigest())
            for n in ("one", "two", "three")}
    for name in keys:
        store.delete_document(kb_tenant, kb_id, f"{name}.md")

    class Stuck(FsBlobStore):
        async def delete(self, key):
            if key == keys["two"]:
                raise OSError("no")
            await super().delete(key)

    monkeypatch.setattr(attachments, "_store", Stuck(blobs.root))
    now = datetime.now(timezone.utc)
    kb_original_sweep.sweep_once(worker.engine, days=1, scheduled_at=now)
    result = kb_original_sweep.sweep_once(worker.engine, days=1, scheduled_at=now + timedelta(days=2))
    assert result["failures"] >= 1 and result["complete"]
    assert [(blobs.root / keys[n]).exists() for n in ("one", "two", "three")] == [False, True, False]


def test_the_sweep_is_scheduled_by_default_and_off_removes_it(worker, monkeypatch):
    from dbos import DBOS

    monkeypatch.delenv("EAP_KB_ORIGINAL_SWEEP_SCHEDULE", raising=False)
    assert kb_original_sweep.apply_kb_original_sweep_schedule() == "applied"
    assert DBOS.get_schedule(kb_original_sweep.SCHEDULE_NAME)["context"] == {"days": 30}
    monkeypatch.setenv("EAP_KB_ORIGINAL_SWEEP_SCHEDULE", "off")
    assert kb_original_sweep.apply_kb_original_sweep_schedule() == "removed"
    assert DBOS.get_schedule(kb_original_sweep.SCHEDULE_NAME) is None


def test_the_scheduled_workflow_sweeps(worker, store, kb_tenant, blobs):
    from dbos import DBOS

    kb_id = create_kb(store, kb_tenant)
    ledger = kb_originals.OriginalLedger(worker.engine)
    key = original_blob_key(kb_tenant, kb_id, hashlib.sha256(b"orphan").hexdigest())
    ledger.claim(kb_tenant, key)
    path = blobs.root / key
    path.parent.mkdir(parents=True)
    path.write_bytes(b"orphan")
    ledger.mark(datetime.now(timezone.utc) - timedelta(days=40))
    summary = DBOS.start_workflow(
        kb_original_sweep.kb_original_sweep, datetime.now(timezone.utc), {"days": 30}
    ).get_result()
    assert summary["deleted"] >= 1 and not path.exists()


def test_the_image_estimate_reads_a_stored_original(worker, store, kb_tenant, blobs):
    from eap_worker import kb_image_estimate

    kb_id = create_kb(store, kb_tenant)
    put(store, kb_tenant, kb_id, PDF, key="a.pdf", moved=True)
    report = asyncio.run(kb_image_estimate.estimate(store, kb_tenant, kb_id, "embedded"))
    assert report["documents_read"] == 1 and report["documents_failed"] == {}
