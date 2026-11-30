"""Images in knowledge bases through the API (docs/knowledge/images.md): turning them on, the image
model requirement, re-extract selection, the authorised image route and deletion."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json

import pytest

from eap_blob_store import BlobNotFound
from eap_run_store.knowledge import ChunkInput, KnowledgeStore
from eap_schemas.knowledge import image_blob_key

from .run_helpers import requires_pg
from .test_knowledge_api import API, _create_kb, _knowledge_env, kb_cleanup  # noqa: F401 - fixtures
from .test_runs import fake_dbos, pg, tenant_of, stream_settings, deltas  # noqa: F401 - fixtures

pytestmark = requires_pg

PNG = b"\x89PNG\r\n\x1a\n" + b"\x01" * 64
SHA = hashlib.sha256(PNG).hexdigest()
PDF = base64.b64encode(b"%PDF-1.7\n%stub").decode()
IMAGE_MODELS = "EAP_IMAGE_EMBEDDING_MODELS"


def _record(sha: str = SHA) -> dict:
    return {"sha256": sha, "media_type": "image/png", "size": len(PNG), "width": 200, "height": 200, "page": 3,
            "source": "page", "caption": "Figure 1. Pinout"}


def _put_pdf(client, headers, kb_id, key="ds.pdf"):
    r = client.put(
        f"{API}/knowledge-bases/{kb_id}/documents/{key}",
        json={"content_base64": PDF, "mime_type": "application/pdf"}, headers=headers,
    )
    assert r.status_code == 202, r.text


def _activate(app, tenant: str, kb_id: str, key: str, records: list[dict] | None) -> None:
    """Make the document's version active, as the worker would: one text chunk, and with `records` its
    images (None: the version never had its images extracted)."""
    store = KnowledgeStore(app.state.database_engine)
    document = store.get_document(tenant, kb_id, key)
    store.upsert_chunks(
        tenant, document["id"], 1, 1,
        [ChunkInput(ordinal=0, title="t", text="pins", embed_text="pins " + key,
                    embed_text_hash=hashlib.sha256(key.encode()).hexdigest(), approx_tokens=1)],
        metadata={},
    )
    if records is not None:
        store.upsert_image_chunks(
            tenant, document["id"], 1, 1, records, stamp="pages:1", metadata={}, extractor_version=1
        )
    batch = []
    while rows := store.next_unembedded_batch(tenant, kb_id, 1, document_id=document["id"], doc_version=1):
        batch = rows
        store.write_embeddings(tenant, kb_id, 1, {c.id: [1.0] * 1536 for c in batch}, embedding_model="test:hash")
    assert store.finalize_document(tenant, document["id"], 1, 1, embedding_model="test:hash").status == "switched"


def _store_blob(app, tenant: str, kb_id: str) -> str:
    key = image_blob_key(tenant, kb_id, SHA)

    async def chunks():
        yield PNG

    asyncio.run(app.state.blob_store.put(key, chunks(), len(PNG), "image/png"))
    return key


def test_images_need_an_image_capable_model(pg, tenant_of, kb_cleanup, monkeypatch):
    client, _ = pg
    _, headers = tenant_of()
    body = {"name": "Imgs", "embedding_model": "litellm:emb-small", "chunking": {"extract": {"pdf_images": "pages"}}}
    refused = client.post(f"{API}/knowledge-bases", json=body, headers=headers)
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "image_model_required" and IMAGE_MODELS in refused.json()["detail"]

    kb = _create_kb(client, headers, "Plain", "litellm:emb-small")
    url = f"{API}/knowledge-bases/{kb['id']}"
    refused = client.patch(url, json={"pdf_images": "embedded"}, headers=headers)
    assert refused.status_code == 422 and refused.json()["code"] == "image_model_required"
    assert client.patch(url, json={"pdf_images": "off"}, headers=headers).status_code == 200
    assert client.patch(url, json={"pdf_images": None}, headers=headers).status_code == 422
    assert client.patch(url, json={"pdf_images": "all"}, headers=headers).status_code == 422

    monkeypatch.setenv(IMAGE_MODELS, "litellm:emb-small")
    on = client.patch(url, json={"pdf_images": "pages", "description": "ds"}, headers=headers)
    assert on.status_code == 200, on.text
    assert on.json()["chunking"]["extract"] == {"pdf_images": "pages"} and on.json()["description"] == "ds"
    off = client.patch(url, json={"pdf_images": "off"}, headers=headers)
    assert "extract" not in off.json()["chunking"]


def test_a_knowledge_base_says_whether_its_model_takes_images(pg, tenant_of, fake_dbos, kb_cleanup, monkeypatch):
    client, _ = pg
    _, headers = tenant_of()
    kb = _create_kb(client, headers, "Plain", "litellm:emb-small")
    url = f"{API}/knowledge-bases/{kb['id']}"
    assert client.get(url, headers=headers).json()["image_capable"] is False
    monkeypatch.setenv(IMAGE_MODELS, "litellm:emb-small")
    assert client.get(url, headers=headers).json()["image_capable"] is True
    # A pending reindex model that takes none also refuses turning images on (as PATCH does).
    pending = client.post(f"{url}/reindex", json={"embedding_model": "test:hash768"}, headers=headers)
    assert pending.status_code == 202, pending.text
    assert client.get(url, headers=headers).json()["image_capable"] is False
    assert client.patch(url, json={"pdf_images": "pages"}, headers=headers).status_code == 422


def test_a_reindex_keeps_an_image_capable_model(pg, tenant_of, kb_cleanup, monkeypatch):
    client, app = pg
    tenant, headers = tenant_of()
    kb = _create_kb(client, headers)
    _put_pdf(client, headers, kb["id"])
    _activate(app, tenant, kb["id"], "ds.pdf", [_record()])
    url = f"{API}/knowledge-bases/{kb['id']}/reindex"
    for dry_run in (True, False):  # image chunks exist, and emb-small takes none
        refused = client.post(url, json={"embedding_model": "litellm:emb-small", "dry_run": dry_run}, headers=headers)
        assert refused.status_code == 409 and refused.json()["code"] == "image_model_required", refused.text
    assert client.post(url, json={"embedding_model": "test:hash768", "dry_run": True}, headers=headers).status_code == 200


def test_reextract_outdated_selects_the_documents_without_current_images(pg, tenant_of, fake_dbos, kb_cleanup, monkeypatch):
    client, app = pg
    tenant, headers = tenant_of()
    kb = _create_kb(client, headers)
    url = f"{API}/knowledge-bases/{kb['id']}"
    for key in ("done.pdf", "old.pdf"):
        _put_pdf(client, headers, kb["id"], key)
    _activate(app, tenant, kb["id"], "done.pdf", [])
    _activate(app, tenant, kb["id"], "old.pdf", None)

    def selected() -> list[str]:
        r = client.post(f"{url}/reextract", json={"only_outdated": True, "dry_run": True}, headers=headers)
        assert r.status_code == 200, r.text
        return [d["document_key"] for d in r.json()["documents"]]

    # Both PDFs lack a worker extraction record here, so compare with what images add.
    monkeypatch.setattr(KnowledgeStore, "outdated_extraction_documents", lambda *a, **k: [])
    assert selected() == []  # images off
    assert client.patch(url, json={"pdf_images": "pages"}, headers=headers).status_code == 200
    assert selected() == ["old.pdf"]
    assert client.patch(url, json={"pdf_images": "embedded"}, headers=headers).status_code == 200
    assert selected() == ["done.pdf", "old.pdf"]  # processed with another setting
    monkeypatch.setenv(IMAGE_MODELS, "litellm:other")
    assert selected() == []  # the worker would take no images


def test_the_image_route_serves_only_what_the_caller_may_read(pg, tenant_of, kb_cleanup):
    client, app = pg
    tenant, headers = tenant_of()
    _, stranger = tenant_of()
    kb = _create_kb(client, headers)
    _put_pdf(client, headers, kb["id"])
    url = f"{API}/knowledge-bases/{kb['id']}/images/{SHA}"
    key = _store_blob(app, tenant, kb["id"])
    assert client.get(url, headers=headers).status_code == 404  # no active chunk references it
    _activate(app, tenant, kb["id"], "ds.pdf", [_record()])

    r = client.get(url, headers=headers)
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == "image/png" and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert r.headers["cache-control"].startswith("private")

    assert client.get(url).status_code == 401
    assert client.get(url, headers=stranger).status_code == 404
    other = _create_kb(client, headers, "Other")
    assert client.get(f"{API}/knowledge-bases/{other['id']}/images/{SHA}", headers=headers).status_code == 404
    for bad in ("0" * 64, "abc", SHA.upper()):
        assert client.get(f"{API}/knowledge-bases/{kb['id']}/images/{bad}", headers=headers).status_code == 404

    asyncio.run(app.state.blob_store.delete(key))
    gone = client.get(url, headers=headers)
    assert gone.status_code == 410 and gone.json()["code"] == "image_gone"


def test_deleting_a_knowledge_base_removes_its_image_blobs(pg, tenant_of, kb_cleanup):
    client, app = pg
    tenant, headers = tenant_of()
    kb = _create_kb(client, headers)
    _put_pdf(client, headers, kb["id"])
    _activate(app, tenant, kb["id"], "ds.pdf", [_record()])
    key = _store_blob(app, tenant, kb["id"])
    assert client.delete(f"{API}/knowledge-bases/{kb['id']}", headers=headers).status_code == 204

    async def read() -> None:
        async for _ in app.state.blob_store.open(key):
            pass

    with pytest.raises(BlobNotFound):
        asyncio.run(read())


def test_the_search_tester_passes_image_hits_through(pg, tenant_of, kb_cleanup):
    from eap_api.services.knowledge import search_view

    hit = {"n": 1, "kind": "image", "image": {"url": "/api/v1/knowledge-bases/k/images/s"}}
    finished, view = search_view({
        "id": "r", "knowledge_base_id": "k", "status": "completed", "display_status": "completed",
        "output": json.dumps({"hits": [hit]}), "error": None,
    })
    assert finished and view["result"]["hits"] == [hit]
