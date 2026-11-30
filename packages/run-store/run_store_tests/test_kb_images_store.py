"""Image chunks in the knowledge store (docs/knowledge/images.md)."""

from __future__ import annotations

import hashlib
import uuid

import pytest

from eap_run_store import KnowledgeStore
from eap_run_store.knowledge import MAX_BATCH_IMAGES, ChunkInput
from eap_schemas.knowledge import IMAGE_ORDINAL_BASE, image_embed_hash, new_knowledge_base_chunking

MODEL = "test:hash768"
DIMS = 768
STAMP = "pages:1"


def _vector(*hot: float) -> list[float]:
    return [*hot, *([0.0] * (DIMS - len(hot)))]


def _record(n: int, page: int = 1) -> dict:
    return {
        "sha256": hashlib.sha256(f"img{n}".encode()).hexdigest(), "media_type": "image/png", "size": 100,
        "width": 320, "height": 240, "page": page, "source": "page", "caption": f"Figure {n}. Diagram {n}",
        "bbox": [1.0, 2.0, 3.0, 4.0],
    }


@pytest.fixture
def store(engine):
    return KnowledgeStore(engine)


@pytest.fixture
def tenant() -> str:
    return f"t-{uuid.uuid4().hex[:10]}"


def _kb(store, tenant, **extract):
    chunking = new_knowledge_base_chunking(**({"extract": extract} if extract else {}))
    return store.create_knowledge_base(
        tenant, name=f"kb-{uuid.uuid4().hex[:8]}", embedding_model=MODEL, dimensions=DIMS, chunking=chunking
    )


def _document(store, tenant, kb, key="ds.pdf"):
    return store.put_document(
        tenant, kb["id"], document_key=key, title="Datasheet", content="JVBERi0=", mime_type="application/pdf",
        source_url="https://example.test/ds.pdf", metadata={"source": "kb_source"},
    ).document


def _text(ordinal: int = 0, text: str = "pin description") -> ChunkInput:
    return ChunkInput(
        ordinal=ordinal, title="Pins", text=text, embed_text=text,
        embed_text_hash=hashlib.sha256(text.encode()).hexdigest(), approx_tokens=4,
    )


def _upsert(store, tenant, document, kb, records, version=1):
    return store.upsert_image_chunks(
        tenant, document["id"], version, kb["active_generation"], records, stamp=STAMP,
        metadata=document["metadata"], extractor_version=1,
    )


def _ingest(store, tenant, kb, document, records, vectors=None, text="pin description"):
    """One text chunk and `records`, embedded and active."""
    store.upsert_chunks(tenant, document["id"], 1, kb["active_generation"], [_text(text=text)], metadata={})
    _upsert(store, tenant, document, kb, records)
    pending = []
    while batch := store.next_unembedded_batch(tenant, kb["id"], kb["active_generation"]):
        pending.append(batch)
        given = {c.id: (vectors or {}).get(c.image["sha256"] if c.image else "text", _vector(1.0)) for c in batch}
        store.write_embeddings(tenant, kb["id"], kb["active_generation"], given, embedding_model=MODEL)
    assert store.finalize_document(tenant, document["id"], 1, kb["active_generation"], embedding_model=MODEL).status \
        == "switched"
    return pending


def test_image_chunks_are_stored_once_per_slot_and_recorded_on_the_document(store, tenant):
    kb = _kb(store, tenant)
    document = _document(store, tenant, kb)
    first = _upsert(store, tenant, document, kb, [_record(1, 3), _record(2, 5)])
    assert (first.total, first.inserted) == (2, 2)
    assert _upsert(store, tenant, document, kb, [_record(1, 3), _record(2, 5)]).inserted == 0
    assert store.image_extraction(tenant, document["id"]) == {"doc_version": 1, "stamp": STAMP, "images": 2}
    batch = store.next_unembedded_batch(tenant, kb["id"], 1)
    assert [c.ordinal for c in batch] == [IMAGE_ORDINAL_BASE, IMAGE_ORDINAL_BASE + 1]
    assert batch[0].kind == "image" and batch[0].image["sha256"] == _record(1)["sha256"]
    assert batch[0].embed_text_hash == image_embed_hash(_record(1)["sha256"])
    assert batch[0].approx_tokens == 75  # 320 x 240 / 1024
    # A different extraction of the same version replaces what differs.
    assert _upsert(store, tenant, document, kb, [_record(3)]).inserted == 1
    assert [c.image["sha256"] for c in store.next_unembedded_batch(tenant, kb["id"], 1)] == [_record(3)["sha256"]]


def test_a_batch_holds_one_kind_and_few_images(store, tenant):
    kb = _kb(store, tenant)
    a, b = _document(store, tenant, kb, "a.pdf"), _document(store, tenant, kb, "b.pdf")
    for document in (a, b):
        store.upsert_chunks(tenant, document["id"], 1, 1, [_text(0, "one " + document["id"]), _text(1, "two " + document["id"])], metadata={})
        _upsert(store, tenant, document, kb, [_record(n) for n in range(MAX_BATCH_IMAGES + 2)])
    sizes = []
    while batch := store.next_unembedded_batch(tenant, kb["id"], 1):
        assert len({c.kind for c in batch}) == 1
        sizes.append((batch[0].kind, len(batch)))
        store.write_embeddings(tenant, kb["id"], 1, {c.id: _vector(1.0) for c in batch}, embedding_model=MODEL)
    assert all(n <= MAX_BATCH_IMAGES for kind, n in sizes if kind == "image")
    assert sum(n for kind, n in sizes if kind == "text") == 4


def test_the_same_picture_is_embedded_once_per_knowledge_base(store, tenant):
    kb = _kb(store, tenant)
    a, b = _document(store, tenant, kb, "a.pdf"), _document(store, tenant, kb, "b.pdf")
    _ingest(store, tenant, kb, a, [_record(1)])
    _upsert(store, tenant, b, kb, [_record(1, 9)])
    assert store.apply_cached_embeddings(tenant, kb["id"], 1, document_id=b["id"], doc_version=1) == 1


def test_search_returns_images_apart_and_only_when_asked(store, tenant):
    kb = _kb(store, tenant)
    document = _document(store, tenant, kb)
    near, far = _record(1), _record(2)
    _ingest(store, tenant, kb, document, [near, far], vectors={
        "text": _vector(1.0), near["sha256"]: _vector(0.4, 1.0), far["sha256"]: _vector(0.0, 0.0, 1.0),
    })
    query = _vector(1.0, 0.2)
    plain = store.search_snapshot(tenant, [kb["id"]], query, embedding_model=MODEL, top_k=8)
    assert {h.kind for h in plain.hits} == {"text", "image"} and plain.images == []  # unchanged without asking
    result = store.search_snapshot(
        tenant, [kb["id"]], query, embedding_model=MODEL, top_k=8, min_score=0.9, images_top_k=1
    )
    assert [h.kind for h in result.hits] == ["text"]
    (image,) = result.images  # the nearest one, although it is under min_score
    assert image.image["sha256"] == near["sha256"] and image.score < 0.9
    assert image.content == "Figure 1. Diagram 1" and image.metadata["eap"]["page"] == 1
    assert image.anchor_url == "https://example.test/ds.pdf#page=1"


def test_an_image_is_found_only_through_an_active_chunk_of_the_tenant(store, tenant):
    kb = _kb(store, tenant)
    document = _document(store, tenant, kb)
    record = _record(1)
    _upsert(store, tenant, document, kb, [record])
    assert store.find_image(tenant, [kb["id"]], record["sha256"]) is None  # not active yet
    assert store.has_image_chunks(tenant, [kb["id"]]) is True
    _ingest(store, tenant, kb, document, [record])
    found = store.find_image(tenant, [kb["id"]], record["sha256"])
    assert (found["kb_id"], found["document_key"], found["image"]["page"]) == (kb["id"], "ds.pdf", 1)
    assert store.find_image("someone-else", [kb["id"]], record["sha256"]) is None
    assert store.find_image(tenant, [kb["id"]], "0" * 64) is None
    assert store.find_image(tenant, [kb["id"]], "../etc/passwd") is None
    assert store.image_hashes(tenant, kb["id"]) == [record["sha256"]]
    store.delete_document(tenant, kb["id"], "ds.pdf")
    assert store.find_image(tenant, [kb["id"]], record["sha256"]) is None


def test_documents_missing_images_are_those_not_processed_with_the_current_setting(store, tenant):
    kb = _kb(store, tenant)
    done, old = _document(store, tenant, kb, "done.pdf"), _document(store, tenant, kb, "old.pdf")
    _ingest(store, tenant, kb, done, [], text="done")
    store.upsert_chunks(tenant, old["id"], 1, 1, [_text(text="old")], metadata={})
    batch = store.next_unembedded_batch(tenant, kb["id"], 1)
    store.write_embeddings(tenant, kb["id"], 1, {c.id: _vector(1.0) for c in batch}, embedding_model=MODEL)
    store.finalize_document(tenant, old["id"], 1, 1, embedding_model=MODEL)
    missing = lambda stamp: [d["document_key"] for d in store.documents_missing_images(tenant, kb["id"], stamp, ["application/pdf"])]
    assert missing(STAMP) == ["old.pdf"]  # `done` was processed, with no images
    assert missing("embedded:1") == ["done.pdf", "old.pdf"]
    assert store.documents_missing_images(tenant, kb["id"], STAMP, ["text/plain"]) == []


def test_a_reindex_copies_image_chunks(store, tenant):
    kb = _kb(store, tenant)
    document = _document(store, tenant, kb)
    _ingest(store, tenant, kb, document, [_record(1)])
    pending = store.start_reindex(tenant, kb["id"], embedding_model="test:hash", dimensions=1536)["pending_generation"]
    store.copy_generation_chunks(tenant, kb["id"], pending)
    batches = []
    while batch := store.next_unembedded_batch(tenant, kb["id"], pending):
        batches.append(batch)
        store.write_embeddings(tenant, kb["id"], pending, {c.id: [1.0] * 1536 for c in batch}, embedding_model="test:hash")
    assert [b[0].kind for b in batches] == ["text", "image"]
    assert batches[1][0].image["sha256"] == _record(1)["sha256"]


def test_pdf_images_is_set_and_removed_on_a_knowledge_base(store, tenant):
    kb = _kb(store, tenant)
    on = store.set_pdf_images(tenant, kb["id"], "pages")
    assert on["chunking"]["extract"] == {"pdf_images": "pages"}
    assert store.set_pdf_images(tenant, kb["id"], "off")["chunking"] == kb["chunking"]
    keeps = _kb(store, tenant, pdf_headings="font")
    assert store.set_pdf_images(tenant, keeps["id"], "embedded")["chunking"]["extract"] == {
        "pdf_headings": "font", "pdf_images": "embedded"}
    assert store.set_pdf_images(tenant, keeps["id"], "off")["chunking"]["extract"] == {"pdf_headings": "font"}
    with pytest.raises(Exception):
        store.set_pdf_images(tenant, str(uuid.uuid4()), "pages")
