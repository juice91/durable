"""kb_ingest with images (docs/knowledge/images.md): the real workflow, sandbox, blob store and
Postgres, with the scripted embedder."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic_ai.exceptions import ModelHTTPError
from sqlalchemy import text

from eap_run_store import KnowledgeStore
from eap_schemas.knowledge import image_blob_key, new_knowledge_base_chunking
from eap_worker import embeddings, extract_sandbox, kb_ingest
from eap_worker.attachments import blob_store
from worker_tests.conftest import APP_VERSION, event_rows, wait_terminal
from worker_tests.kb_ingest_helpers import assert_contiguous, cleanup_knowledge, enqueue_kb_ingest, usage_rows
from worker_tests.test_conversation import step_names
from worker_tests.test_kb_extract_chunk import put, split_input
from worker_tests.test_kb_source_sync import env, fake, launched  # noqa: F401  (fixtures)

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "packages" / "knowledge"))
from knowledge_tests.pdf_fixtures import Picture, body_lines, build_pdf, pictures_pdf  # noqa: E402

TEXT = ["Pin configuration of the UART device and all of its signals.", "Figure 4-1. Package pinout"]
PROSE = ["The supply needs a decoupling capacitor close to the device pins."]


@pytest.fixture
def kb_tenant(tenant, worker) -> Iterator[str]:
    yield tenant
    cleanup_knowledge(worker.engine, tenant)


@pytest.fixture
def store(worker) -> KnowledgeStore:
    return KnowledgeStore(worker.engine)


@pytest.fixture
def image_calls(monkeypatch) -> list[int]:
    """Spies on the image embedding call: the number of images of each call."""
    calls: list[int] = []
    real = embeddings.embed_images

    async def spy(*args, **kwargs):
        calls.append(len(kwargs["images"]))
        return await real(*args, **kwargs)

    monkeypatch.setattr(embeddings, "embed_images", spy)
    return calls


def make_kb(store, tenant, mode: str | None = "embedded") -> str:
    chunking = new_knowledge_base_chunking(**({"extract": {"pdf_images": mode}} if mode else {}))
    return store.create_knowledge_base(
        tenant, name=f"kb-{uuid.uuid4().hex[:8]}", embedding_model="test:hash", dimensions=1536, chunking=chunking
    )["id"]


def ingest(client, worker, store, tenant, kb_id, pdf: bytes, key="ds.pdf"):
    doc_id, version, run_id = put(store, tenant, kb_id, pdf=pdf, key=key)
    enqueue_kb_ingest(client, worker.run_store, tenant_id=tenant, kb_id=kb_id,
                      input_json=split_input(doc_id, version), app_version=APP_VERSION, run_id=run_id)
    return doc_id, run_id, wait_terminal(worker.run_store, tenant, run_id, timeout=120)


def chunks(engine, tenant, doc_id) -> list[dict]:
    with engine.connect() as conn:
        return [dict(r) for r in conn.execute(text(
            "SELECT kind, ordinal, content, image, metadata, anchor_url, embedding IS NOT NULL AS embedded"
            " FROM kb_chunks WHERE tenant_id = :t AND document_id = :d ORDER BY ordinal"
        ), {"t": tenant, "d": doc_id}).mappings()]


def read_blob(key: str) -> bytes:
    async def go() -> bytes:
        return b"".join([part async for part in blob_store().open(key)])

    return asyncio.run(go())


def phases(engine, run_id) -> list[dict]:
    return [e[3] for e in event_rows(engine, run_id) if e[2] == "ingest_progress" and e[3]["phase"] == "images"]


def two_pictures() -> bytes:
    return pictures_pdf([(TEXT, [Picture(seed=1)]), (PROSE, [Picture(seed=2, kind="jpeg", width=300, height=200)])])


def test_a_pdf_ingests_its_images_next_to_its_text(client, worker, worker_settings, store, kb_tenant, image_calls):
    kb_id = make_kb(store, kb_tenant)
    doc_id, run_id, run = ingest(client, worker, store, kb_tenant, kb_id, two_pictures())
    assert run["status"] == "completed", run["error"]
    names = step_names(worker_settings.dbos_system_schema, run_id)
    assert names.index("eap.kb_extract_images") == names.index("eap.kb_extract_chunk") + 1

    rows = chunks(worker.engine, kb_tenant, doc_id)
    text_rows, image_rows = [r for r in rows if r["kind"] == "text"], [r for r in rows if r["kind"] == "image"]
    assert text_rows and len(image_rows) == 2 and all(r["embedded"] for r in rows)
    first = image_rows[0]
    assert first["content"] == "Figure 4-1. Package pinout" and first["metadata"]["eap"]["page"] == 1
    assert first["anchor_url"].endswith("#page=1")
    assert first["image"]["bbox"] == [72.0, 100.0, 172.0, 180.0]
    for row in image_rows:  # the bytes are in the blob store under their hash
        data = read_blob(image_blob_key(kb_tenant, kb_id, row["image"]["sha256"]))
        assert len(data) == row["image"]["size"]

    document = store.get_document_by_id(kb_tenant, doc_id)
    assert document["status"] == "ready" and document["chunk_count"] == len(rows)
    assert store.image_extraction(kb_tenant, doc_id) == {"doc_version": 1, "stamp": "embedded:1", "images": 2}
    assert image_calls == [2]
    events = event_rows(worker.engine, run_id)
    assert_contiguous(events)
    (images,) = phases(worker.engine, run_id)
    assert (images["images"], images["warning"], images["total"]) == (2, None, len(rows))
    assert len(usage_rows(worker.engine, run_id)) == 2  # one for the text batch, one for the image batch
    assert "base64" not in json.dumps([e[3] for e in events])


def test_pages_mode_renders_captioned_pages(client, worker, store, kb_tenant):
    kb_id = make_kb(store, kb_tenant, "pages")
    doc_id, _, run = ingest(client, worker, store, kb_tenant, kb_id, pictures_pdf([(TEXT, []), (PROSE, [])]))
    assert run["status"] == "completed", run["error"]
    (image,) = [r for r in chunks(worker.engine, kb_tenant, doc_id) if r["kind"] == "image"]
    assert image["image"]["source"] == "page" and image["image"]["page"] == 1


def test_a_picture_shared_by_documents_is_embedded_once(client, worker, store, kb_tenant, image_calls):
    kb_id = make_kb(store, kb_tenant)
    ingest(client, worker, store, kb_tenant, kb_id, pictures_pdf([(TEXT, [Picture(seed=7)])]), key="a.pdf")
    doc_id, _, run = ingest(
        client, worker, store, kb_tenant, kb_id, pictures_pdf([(PROSE, [Picture(seed=7)])]), key="b.pdf"
    )
    assert run["status"] == "completed", run["error"]
    assert image_calls == [1]
    assert [r["embedded"] for r in chunks(worker.engine, kb_tenant, doc_id) if r["kind"] == "image"] == [True]


@pytest.mark.parametrize("mode", [None, "off"])
def test_a_knowledge_base_without_images_runs_as_before(client, worker, worker_settings, store, kb_tenant, mode):
    kb_id = make_kb(store, kb_tenant, mode)
    doc_id, run_id, run = ingest(client, worker, store, kb_tenant, kb_id, two_pictures())
    assert run["status"] == "completed", run["error"]
    assert "eap.kb_extract_images" not in step_names(worker_settings.dbos_system_schema, run_id)
    assert {r["kind"] for r in chunks(worker.engine, kb_tenant, doc_id)} == {"text"}


def test_a_model_that_takes_no_images_skips_them(client, worker, worker_settings, store, kb_tenant, monkeypatch):
    monkeypatch.setenv("EAP_IMAGE_EMBEDDING_MODELS", "litellm:some-image-model")
    kb_id = make_kb(store, kb_tenant)
    doc_id, run_id, run = ingest(client, worker, store, kb_tenant, kb_id, two_pictures())
    assert run["status"] == "completed", run["error"]
    assert "eap.kb_extract_images" not in step_names(worker_settings.dbos_system_schema, run_id)
    assert {r["kind"] for r in chunks(worker.engine, kb_tenant, doc_id)} == {"text"}


def _text_only_but_ready(worker, store, tenant, doc_id, run_id, run, warning: str) -> None:
    assert run["status"] == "completed", run["error"]
    assert {r["kind"] for r in chunks(worker.engine, tenant, doc_id)} == {"text"}
    assert store.get_document_by_id(tenant, doc_id)["status"] == "ready"
    assert phases(worker.engine, run_id)[-1]["warning"] == warning
    assert store.image_extraction(tenant, doc_id) is None  # a re-extract selects it again


def test_a_failed_image_extraction_still_ingests_the_text(client, worker, store, kb_tenant, monkeypatch):
    async def broken(*args, **kwargs):
        from eap_knowledge import ExtractionFailed

        raise ExtractionFailed("extract_memory")

    monkeypatch.setattr(extract_sandbox, "extract_images_in_sandbox", broken)
    kb_id = make_kb(store, kb_tenant)
    doc_id, run_id, run = ingest(client, worker, store, kb_tenant, kb_id, two_pictures())
    _text_only_but_ready(worker, store, kb_tenant, doc_id, run_id, run, "extract_memory")


def test_a_blob_store_that_fails_still_ingests_the_text(client, worker, store, kb_tenant, monkeypatch):
    class Down:
        async def put(self, *args, **kwargs):
            raise OSError("the store is down")

    monkeypatch.setattr("eap_worker.attachments._store", Down())
    kb_id = make_kb(store, kb_tenant)
    doc_id, run_id, run = ingest(client, worker, store, kb_tenant, kb_id, two_pictures())
    _text_only_but_ready(worker, store, kb_tenant, doc_id, run_id, run, "image_storage_failed")


def test_images_the_provider_refuses_are_dropped_and_the_text_goes_on(client, worker, store, kb_tenant, monkeypatch):
    async def refuse(*args, **kwargs):
        raise ModelHTTPError(400, "test:hash")

    monkeypatch.setattr(embeddings, "embed_images", refuse)
    kb_id = make_kb(store, kb_tenant)
    doc_id, run_id, run = ingest(client, worker, store, kb_tenant, kb_id, two_pictures())
    _text_only_but_ready(worker, store, kb_tenant, doc_id, run_id, run, "embedding_failed")
    document = store.get_document_by_id(kb_tenant, doc_id)
    assert document["chunk_count"] == len(chunks(worker.engine, kb_tenant, doc_id))


def test_a_pdf_without_images_records_that_it_was_processed(client, worker, store, kb_tenant, image_calls):
    kb_id = make_kb(store, kb_tenant)
    doc_id, _, run = ingest(client, worker, store, kb_tenant, kb_id, build_pdf([body_lines(0)]))
    assert run["status"] == "completed", run["error"]
    assert store.image_extraction(kb_tenant, doc_id)["images"] == 0 and image_calls == []


def test_a_reindex_embeds_the_stored_images_with_the_new_model(client, worker, store, kb_tenant, image_calls):
    kb_id = make_kb(store, kb_tenant)
    doc_id, _, run = ingest(client, worker, store, kb_tenant, kb_id, two_pictures())
    assert run["status"] == "completed", run["error"]
    image_calls.clear()
    kb = store.start_reindex(kb_tenant, kb_id, embedding_model="test:hash768", dimensions=768)
    run_id = enqueue_kb_ingest(
        client, worker.run_store, tenant_id=kb_tenant, kb_id=kb_id,
        input_json=json.dumps({"embed_split": True, "reindex": kb["pending_generation"]}, sort_keys=True),
        app_version=APP_VERSION,
    )
    run = wait_terminal(worker.run_store, kb_tenant, run_id, timeout=90)
    assert run["status"] == "completed", run["error"]
    assert image_calls == [2]
    rows = chunks(worker.engine, kb_tenant, doc_id)
    assert [r["kind"] for r in rows].count("image") == 2 and all(r["embedded"] for r in rows)


def test_the_images_step_can_run_again(worker, store, kb_tenant):
    kb_id = make_kb(store, kb_tenant)
    doc_id, version, run_id = put(store, kb_tenant, kb_id, pdf=two_pictures(), key="again.pdf")
    worker.run_store.create_kb_ingest_run(kb_tenant, kb_id, split_input(doc_id, version), run_id)

    def step():
        return asyncio.run(kb_ingest.kb_extract_images_step(
            str(run_id), kb_tenant, kb_id, doc_id, version, "embedded", "embedded:1"
        ))

    first, again = step(), step()
    assert (first["images"], first["inserted"]) == (2, 2)
    assert (again["images"], again["inserted"], again["total"]) == (2, 0, first["total"])


def test_bad_image_settings_fail_the_start(monkeypatch):
    monkeypatch.setenv("EAP_VISION_MODELS", "gpt")
    with pytest.raises(ValueError, match="EAP_VISION_MODELS"):
        kb_ingest.validate_settings()


def test_the_estimate_reads_and_writes_nothing(worker, worker_settings, store, kb_tenant, monkeypatch, capsys):
    from eap_worker import kb_image_estimate

    kb_id = make_kb(store, kb_tenant, mode=None)
    put(store, kb_tenant, kb_id, pdf=pictures_pdf([(TEXT, [Picture(seed=1)])]), key="a.pdf")
    put(store, kb_tenant, kb_id, pdf=pictures_pdf([(PROSE, [Picture(seed=1), Picture(seed=2)])]), key="b.pdf")
    put(store, kb_tenant, kb_id, pdf=b"%PDF-1.7 broken", key="c.pdf")
    put(store, kb_tenant, kb_id, markdown="# notes", key="d.md")

    async def refuse(*args, **kwargs):
        raise AssertionError("the estimate must not store or embed")

    monkeypatch.setattr(embeddings, "embed_images", refuse)
    report = asyncio.run(kb_image_estimate.estimate(store, kb_tenant, kb_id, "embedded"))
    assert (report["pdf_documents"], report["documents_read"], report["sampled"]) == (3, 2, False)
    assert sum(report["documents_failed"].values()) == 1
    measured = report["measured"]
    assert (measured["images"], measured["embedding_requests"], measured["documents_with_images"]) == (3, 2, 2)
    assert measured["image_bytes"] > measured["stored_bytes"] > 0
    with worker.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM kb_chunks WHERE tenant_id = :t"), {"t": kb_tenant}).scalar() == 0

    monkeypatch.setenv("EAP_DATABASE_URL", worker_settings.app_database_url)
    assert kb_image_estimate.main(
        ["--tenant", kb_tenant, "--knowledge-base", kb_id, "--mode", "embedded", "--sample", "1"]
    ) == 0
    out = capsys.readouterr().out
    assert "3 PDF documents, 1 read" in out and "estimated total" in out and "embedding_requests" in out
    assert kb_image_estimate.main(["--tenant", "nobody", "--knowledge-base", kb_id, "--mode", "pages"]) == 1


def test_a_source_synced_datasheet_gets_the_knowledge_base_image_setting(env, launched):
    """A knowledge base source (the datasheet catalogues) submits PDFs through the shared hand-off, so
    its ingest runs take the knowledge base's `pdf_images` with no setting of their own."""
    from eap_worker import kb_source_sync as sync
    from eap_kb_sources import DocumentPolicy

    env.kb.set_pdf_images(env.tenant, env.kb_id, "pages")
    facade = sync.WorkerStoreFacade(env.tenant, env.source.id, env.kb_id, str(uuid.uuid4()), DocumentPolicy())
    product = facade.upsert_entity("TPS1", identifiers=[("mpn", "TPS1", True)])
    queued = facade.submit_document(
        product, "datasheet", "https://example.test/ds.pdf", two_pictures(), mime_type="application/pdf"
    )
    assert queued == "queued"
    (launch,) = launched
    started = asyncio.run(kb_ingest.start_ingest_step(
        str(launch["run_id"]), env.tenant, env.kb_id, launch["input_json"]
    ))
    assert started["extractor"] == "pdf" and started["images"] == {"mode": "pages", "stamp": "pages:1"}
