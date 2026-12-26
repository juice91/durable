"""Document originals and the API (docs/knowledge/originals.md): an upload keeps the original in the database;
what it answers for a document the move has taken to the blob store, and when that store fails."""

from __future__ import annotations

import base64
import hashlib
from functools import partial

import pytest
from sqlalchemy import text

from eap_blob_store import FsBlobStore
from eap_blob_store.originals import content_bytes, write_original
from eap_run_store import KnowledgeStore, kb_originals

from .run_helpers import requires_pg
from .test_knowledge_api import API, _create_kb, _knowledge_env, kb_cleanup  # noqa: F401 - fixtures
from .test_runs import fake_dbos, pg, tenant_of, stream_settings, deltas  # noqa: F401 - fixtures

pytestmark = requires_pg

PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF\n"
TEXT = "# Guide\n\nThe original text.\n"


@pytest.fixture
def blobs(pg, tmp_path, monkeypatch):
    """The API's blob store, in a directory this test can look into."""
    _, app = pg
    store = FsBlobStore(tmp_path / "blobs")
    monkeypatch.setattr(app.state, "blob_store", store)
    return store


def _url(kb, key):
    return f"{API}/knowledge-bases/{kb['id']}/documents/{key}"


def _row(app, doc_id):
    with app.state.database_engine.connect() as conn:
        return conn.execute(text(
            "SELECT content, original_key, original_size, original_sha256 FROM kb_documents WHERE id = :i"),
            {"i": doc_id}).mappings().one()


def _get(client, headers, kb, key):
    return client.get(_url(kb, key) + "?include_content=true", headers=headers)


def _move(app, blobs, tenant, kb, doc_id):
    """As the operator's move leaves a document: its bytes in the blob store, `content` NULL."""
    with app.state.database_engine.connect() as conn:
        found = conn.execute(text(
            "SELECT content, mime_type, latest_version, content_hash FROM kb_documents WHERE id = :i"),
            {"i": doc_id}).mappings().one()
    content = found["content"]
    original = kb_originals.save_original(
        kb_originals.OriginalLedger(app.state.database_engine), partial(write_original, blobs), tenant, kb["id"],
        content_bytes(content, binary=found["mime_type"] == "application/pdf"))
    assert KnowledgeStore(app.state.database_engine).move_original(
        tenant, doc_id, original=original, latest_version=found["latest_version"], mime_type=found["mime_type"],
        content_hash=found["content_hash"], content_md5=hashlib.md5(content.encode()).hexdigest())


def _upload(client, headers, kb, key, content):
    r = client.put(_url(kb, key), json={"content": content, "mime_type": "text/markdown"}, headers=headers)
    assert r.status_code in (200, 202), r.text
    return r.json()


@pytest.mark.parametrize("key,body,stored", [
    ("m.pdf", {"content_base64": base64.b64encode(PDF).decode(), "mime_type": "application/pdf"},
     base64.b64encode(PDF).decode()),
    ("t.md", {"content": TEXT, "mime_type": "text/markdown"}, TEXT),
])
def test_an_upload_keeps_its_original_in_the_database_and_needs_no_blob_store(
    pg, tenant_of, fake_dbos, kb_cleanup, blobs, tmp_path, key, body, stored,
):
    client, app = pg
    _, h = tenant_of()
    kb = _create_kb(client, h)
    (tmp_path / "blobs").write_text("not a directory")  # the store is down
    r = client.put(_url(kb, key), json=body, headers=h)
    assert r.status_code == 202, r.text
    assert dict(_row(app, r.json()["document"]["id"])) == {
        "content": stored, "original_key": None, "original_size": None, "original_sha256": None}


def test_the_content_answer_is_the_same_before_and_after_the_move(pg, tenant_of, fake_dbos, kb_cleanup, blobs):
    client, app = pg
    tenant, h = tenant_of()
    kb = _create_kb(client, h)
    doc = _upload(client, h, kb, "t.md", TEXT)["document"]
    before = _get(client, h, kb, "t.md").json()
    assert before["content"] == TEXT and "original_key" not in before
    _move(app, blobs, tenant, kb, doc["id"])
    assert _row(app, doc["id"])["content"] is None
    assert _get(client, h, kb, "t.md").json() == before


def test_a_re_upload_of_a_moved_document(pg, tenant_of, fake_dbos, kb_cleanup, blobs):
    client, app = pg
    tenant, h = tenant_of()
    kb = _create_kb(client, h)
    doc = _upload(client, h, kb, "t.md", TEXT)["document"]
    _move(app, blobs, tenant, kb, doc["id"])
    assert _upload(client, h, kb, "t.md", TEXT)["unchanged"] is True  # nothing new: it stays moved
    assert _row(app, doc["id"])["content"] is None
    _upload(client, h, kb, "t.md", "newer")
    assert dict(_row(app, doc["id"])) == {
        "content": "newer", "original_key": None, "original_size": None, "original_sha256": None}
    assert _get(client, h, kb, "t.md").json()["content"] == "newer"


def test_a_missing_original_is_named_on_read(pg, tenant_of, fake_dbos, kb_cleanup, blobs):
    client, app = pg
    tenant, h = tenant_of()
    kb = _create_kb(client, h)
    doc = _upload(client, h, kb, "t.md", TEXT)["document"]
    _move(app, blobs, tenant, kb, doc["id"])
    (blobs.root / _row(app, doc["id"])["original_key"]).unlink()
    r = _get(client, h, kb, "t.md")
    assert r.status_code == 503 and r.json()["code"] == "original_missing", r.text
    assert client.get(_url(kb, "t.md"), headers=h).status_code == 200  # without content, nothing is read


def test_another_tenants_key_on_a_row_is_never_read(pg, tenant_of, fake_dbos, kb_cleanup, blobs):
    client, app = pg
    tenant, h = tenant_of()
    their_tenant, other = tenant_of()
    mine, theirs = _create_kb(client, h), _create_kb(client, other)
    a = client.put(_url(mine, "a.md"), json={"content": "mine", "mime_type": "text/markdown"}, headers=h).json()
    b = client.put(_url(theirs, "b.md"), json={"content": "theirs", "mime_type": "text/markdown"}, headers=other).json()
    _move(app, blobs, tenant, mine, a["document"]["id"])
    _move(app, blobs, their_tenant, theirs, b["document"]["id"])
    row = _row(app, b["document"]["id"])
    with app.state.database_engine.begin() as conn:
        conn.execute(text(
            "UPDATE kb_documents SET original_key = :k, original_size = :s, original_sha256 = :h WHERE id = :i"),
            {"k": row["original_key"], "s": row["original_size"], "h": row["original_sha256"],
             "i": a["document"]["id"]})
    r = _get(client, h, mine, "a.md")
    assert r.status_code == 503 and "theirs" not in r.text
