"""Images in retrieval (docs/knowledge/images.md): `retrieve`, `knowledge.search` and
`view_knowledge_image` over a knowledge base ingested by the real workflow."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid

import pytest
from sqlalchemy import text

from eap_knowledge.images import encode_png
from eap_run_store import KnowledgeStore, SearchHit
from eap_schemas.knowledge import MAX_RETRIEVE_RESULT_BYTES, image_blob_key
from eap_worker.attachments import blob_store
from eap_worker.models import hash_embedding
from eap_worker.platform_tools import format_results, merge_hits, source_record, strip_knowledge_images
from worker_tests.conftest import event_rows
from worker_tests.test_retrieve import by_type, hit, ingest, kb_tenant, make_kb, rag_spec, run  # noqa: F401

SHA = "ab" * 32


def image_hit(n: int = 9, score: float = 0.2, sha: str = SHA) -> SearchHit:
    return SearchHit(
        chunk_id=f"i{n}", kb_id="11111111-1111-1111-1111-111111111111", document_id="d", document_key="ds.pdf",
        document_title="Datasheet", doc_version=1, generation=1, ordinal=1_000_000 + n, title="Datasheet, page 12",
        heading_path=(), anchor_url="https://x.test/ds.pdf#page=12", content="Figure 7-1. Block Diagram",
        metadata={"eap": {"extractor": "pdf", "extractor_version": 1, "page": 12}}, distance=1 - score, score=score,
        kind="image",
        image={"sha256": sha, "media_type": "image/png", "size": 10, "width": 300, "height": 200, "page": 12,
               "source": "page", "caption": "Figure 7-1. Block Diagram"},
    )


def test_images_take_at_most_a_quarter_and_are_not_ranked_against_text():
    texts = [hit(n) for n in range(1, 9)]  # scores 0.9 down to 0.2
    images = [image_hit(n, score=0.05 + n / 1000) for n in range(1, 5)]
    merged = merge_hits(texts, images, 8)
    assert len(merged) == 8 and [h.kind for h in merged] == ["text"] * 6 + ["image"] * 2
    assert [h.chunk_id for h in merged[6:]] == ["i4", "i3"]
    assert [h.kind for h in merge_hits(texts[:1], images, 2)] == ["text", "image"]
    assert merge_hits(texts, [], 3) == texts[:3]  # no images: as before
    assert [h.kind for h in merge_hits([], images, 8)] == ["image", "image"]


def test_an_image_source_shows_its_caption_and_link():
    text_out, sources = format_results([hit(1), image_hit()])
    link = f"/api/v1/knowledge-bases/11111111-1111-1111-1111-111111111111/images/{SHA}"
    assert "[2] Datasheet, page 12 — https://x.test/ds.pdf#page=12" in text_out
    assert "> [Image on page 12] Figure 7-1. Block Diagram" in text_out and f"> Image: {link}" in text_out
    assert sources[1]["kind"] == "image" and sources[1]["page"] == 12
    assert sources[1]["image"] == {
        "sha256": SHA, "url": link, "media_type": "image/png", "width": 300, "height": 200,
        "caption": "Figure 7-1. Block Diagram",
    }
    assert "kind" not in sources[0] and "image" not in source_record(1, hit(1))


def test_long_sections_never_push_the_images_out():
    texts = [hit(n, content="word " * 3000) for n in range(1, 5)]
    out, sources = format_results([*texts, image_hit()])
    assert len(out.encode()) <= MAX_RETRIEVE_RESULT_BYTES
    assert sources[-1].get("kind") == "image" and len(sources) >= 2


def test_history_keeps_a_note_instead_of_the_picture():
    messages = [
        {"kind": "request", "parts": [
            {"part_kind": "user-prompt", "content": [
                "This is an attached file:",
                {"kind": "binary", "data": "AAAA", "media_type": "image/png", "identifier": "kbimg-abcd"},
                {"kind": "binary", "data": "BBBB", "media_type": "image/png", "identifier": "a-chat-attachment"},
            ]},
            {"part_kind": "tool-return", "content": "Attached."},
        ]},
        {"kind": "response", "parts": [{"part_kind": "text", "content": "ok"}]},
    ]
    cleaned = strip_knowledge_images(messages)
    dumped = json.dumps(cleaned)
    assert "AAAA" not in dumped and "was shown here" in dumped and "BBBB" in dumped
    assert cleaned[1] == messages[1] and "AAAA" in json.dumps(messages)  # pure


# --------------------------------------------------------------------------- the workflow

PICTURE = encode_png(200, 200, b"\x80" * 120_000, color_type=2, text={"label": "printer paper path diagram"})


def add_image(worker, tenant: str, kb: dict, document: dict) -> str:
    """One active image chunk of the document, as eap.kb_extract_images and the embed steps leave it."""
    store = KnowledgeStore(worker.engine)
    sha = hashlib.sha256(PICTURE).hexdigest()

    async def once():
        yield PICTURE

    asyncio.run(blob_store().put(image_blob_key(tenant, kb["id"], sha), once(), len(PICTURE), "image/png"))
    store.upsert_image_chunks(
        tenant, document["id"], 1, 1,
        [{"sha256": sha, "media_type": "image/png", "size": len(PICTURE), "width": 200, "height": 200, "page": 2,
          "source": "embedded", "caption": "Figure 1. Paper path"}],
        stamp="embedded:1", metadata={}, extractor_version=1,
    )
    batch = store.next_unembedded_batch(tenant, kb["id"], 1)
    store.write_embeddings(
        tenant, kb["id"], 1, {c.id: hash_embedding("printer paper path diagram", 1536) for c in batch},
        embedding_model="test:hash",
    )
    return sha


@pytest.fixture
def printer(worker, kb_tenant):
    kb = make_kb(worker, kb_tenant)
    document = ingest(worker, kb_tenant, kb, "manual.md", [("Paper jams", "Open tray two and pull the paper out.")])
    return kb, add_image(worker, kb_tenant, kb, document)


def stored_messages(engine, run_id) -> str:
    with engine.connect() as conn:
        return json.dumps(conn.execute(text("SELECT messages FROM runs WHERE id = :r"), {"r": str(run_id)}).scalar())


def test_a_vision_model_looks_at_a_retrieved_image(worker, client, kb_tenant, printer, monkeypatch):
    monkeypatch.setenv("EAP_VISION_MODELS", "test:vision")
    kb, sha = printer
    run_id, finished = run(worker, client, kb_tenant, rag_spec({"id": kb["id"]}, model="vision"), "paper path diagram")
    assert finished["status"] == "completed", finished["error"]
    assert finished["output"].startswith("Saw 1 image(s). Attached the image from manual.md, page 2. Figure 1. Paper path")
    events = event_rows(worker.engine, run_id)
    results = by_type(events, "tool_result")
    assert [r["tool_name"] for r in results] == ["retrieve", "view_knowledge_image"]
    image = next(s for s in results[0]["sources"] if s.get("kind") == "image")
    assert image["image"]["url"] == f"/api/v1/knowledge-bases/{kb['id']}/images/{sha}"
    # The bytes reach the model, never the stored messages or events.
    encoded = base64.b64encode(PICTURE).decode()[:200]
    assert encoded not in stored_messages(worker.engine, run_id) and encoded not in json.dumps([e[3] for e in events])
    assert "was shown here" in stored_messages(worker.engine, run_id)


def test_another_model_gets_the_caption_and_the_link_only(worker, client, kb_tenant, printer, monkeypatch):
    monkeypatch.delenv("EAP_VISION_MODELS", raising=False)
    kb, sha = printer
    run_id, finished = run(worker, client, kb_tenant, rag_spec({"id": kb["id"]}, model="vision"), "paper path diagram")
    assert finished["status"] == "completed", finished["error"]
    assert finished["output"] == f"Saw 0 image(s). Link: /api/v1/knowledge-bases/{kb['id']}/images/{sha}"


@pytest.mark.parametrize("image", ["0" * 64, "../../secret", "other-knowledge-base"])
def test_view_refuses_what_the_spec_does_not_attach(worker, kb_tenant, printer, image):
    from pydantic_ai import ToolFailed

    from eap_schemas import AgentSpec
    from eap_worker.platform_tools import ViewImageTool

    kb, sha = printer
    other = make_kb(worker, kb_tenant, name="Other")
    if image == "other-knowledge-base":  # a real picture, of a knowledge base the agent does not have
        spec = AgentSpec.model_validate(rag_spec({"id": other["id"]}))
        image = f"/api/v1/knowledge-bases/{kb['id']}/images/{sha}"
    else:
        spec = AgentSpec.model_validate(rag_spec({"id": kb["id"]}))
    tool = ViewImageTool(spec.knowledge_bases, lambda: KnowledgeStore(worker.engine))
    ctx = type("Ctx", (), {"deps": type("Deps", (), {"tenant_id": kb_tenant, "run_id": "r"})()})()
    with pytest.raises(ToolFailed, match="No such image"):
        asyncio.run(tool.call({"image": image}, ctx, None))


def test_the_search_tester_returns_image_hits(worker, kb_tenant, printer):
    from eap_worker.platform_tools import knowledge_search

    kb, sha = printer
    rid = uuid.uuid4()
    worker.run_store.create_tool_run(kb_tenant, "knowledge.search", "{}", rid, knowledge_base_id=kb["id"])
    ctx = type("Ctx", (), {
        "deps": type("Deps", (), {"tenant_id": kb_tenant, "run_id": rid})(), "tool_call_id": "t1",
    })()
    result = asyncio.run(knowledge_search(ctx, kb["id"], "paper path diagram"))
    image = next(h for h in result["hits"] if h.get("kind") == "image")
    assert image["content"] == "Figure 1. Paper path" and image["image"]["sha256"] == sha
    assert image["document_key"] == "manual.md" and image["page"] == 2
