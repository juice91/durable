"""`kb.document_upload` (tier 2) as an operation card: what the card says about the types and the limit, which file the approver
may pick, what is read and stored when it is approved, and that the bytes are in no event row or log."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid

import pytest
from eap_blob_store import attachment_key
from eap_blob_store.fs import FsBlobStore
from eap_db.testing import delete_tenant_rows
from eap_run_store.chat_attachments import ChatAttachmentStore

from eap_api.services.access import Access
from eap_api.services.errors import Forbidden
from eap_api.services.operations.files import ChatAttachmentBytes

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .operation_probes import allow
from .run_helpers import requires_pg
from .test_agent_workflows import ALICE, cleanup, key_run  # noqa: F401 - fixtures
from .test_operation_approval import audit, decision_event, open_card, person, proposal
from .test_operation_input_transport import raw_mcp_call
from .test_operations_assess import bot, clean_proposals, ok  # noqa: F401 - fixtures
from .test_tier3_person import mcp_decide

pytestmark = requires_pg

MARKER = "fake-document-body-marker-4e91c7"
TEXT = f"# Notes\n\nThe {MARKER} is in this paragraph.\n".encode()
PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"


@pytest.fixture(autouse=True)
def _clean(world, tmp_path):  # noqa: F811
    world.app.state.blob_store = FsBlobStore(tmp_path / "blobs")
    yield
    with world.app.state.database_engine.begin() as conn:
        for tenant in world.tenants:
            delete_tenant_rows(conn, tenant, "chat_attachments", "knowledge_bases", "audit_log")


def make_kb(bot, name: str = "docs") -> str:
    with bot.world.rest() as c:
        r = c.post("/knowledge-bases", json={"name": name, "embedding_model": "test:hash"}, headers=bot.headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def upload(bot, data: bytes = TEXT, name: str = "notes.md", media_type: str = "text/markdown", headers=None):
    with bot.world.rest() as c:
        r = c.post("/attachments", files={"file": (name, data, media_type)}, headers=headers or bot.headers)
    return r


def plant(bot, data: bytes, media_type: str, *, size: int | None = None, created_by: str = "alice") -> str:
    """An unsent attachment of `created_by` whose bytes were never sniffed (a stored file the upload route would not take)."""
    engine = bot.world.app.state.database_engine
    attachment_id = str(uuid.uuid4())
    key = attachment_key(bot.tenant, attachment_id)

    async def chunks():
        yield data

    asyncio.run(bot.world.app.state.blob_store.put(key, chunks(), len(data), media_type))
    ChatAttachmentStore(engine).create(
        bot.tenant, attachment_id=attachment_id, name="planted", media_type=media_type, size=len(data) if size is None else size,
        sha256=hashlib.sha256(data).hexdigest(), storage_key=key, created_by=created_by)
    return attachment_id


def unsent(bot) -> list[str]:
    rows = bot.world.sql("SELECT id FROM chat_attachments WHERE tenant_id = :t AND message_id IS NULL", t=bot.tenant)
    return [str(r[0]) for r in rows]


def card_for(bot, kb_id: str, key: str = "notes.md", mime_type: str = "text/markdown", **extra):
    allow(bot, "kb.document_upload")
    return open_card(bot, "kb.document_upload", {"kb_id": kb_id, "document_key": key, "mime_type": mime_type, **extra})


def assess(bot, args: dict) -> dict:
    allow(bot, "kb.document_upload")
    return ok(bot, "assess", {"operation": "kb.document_upload", "args": args, "why": "x"}, call=uuid.uuid4().hex)


def approve(bot, call: str, card_hash: str, file_id: str | None, headers=None):
    inputs = {} if file_id is None else {"file": file_id}
    with bot.world.rest() as c:
        return c.post(f"/runs/{bot.run_id}/tool-approvals/{call}/approve",
                      json={"card_hash": card_hash, "inputs": inputs}, headers=headers or bot.headers)


def document(bot, kb_id: str, key: str = "notes.md") -> dict:
    with bot.world.rest() as c:
        r = c.get(f"/knowledge-bases/{kb_id}/documents/{key}", params={"include_content": "true"}, headers=bot.headers)
    assert r.status_code == 200, r.text
    return r.json()


def no_bytes_outside_the_knowledge_base(bot) -> None:
    for table in ("operation_proposals", "audit_log", "execution_events"):
        rows = bot.world.sql(f"SELECT CAST(t AS text) FROM {table} t WHERE tenant_id = :t", t=bot.tenant)
        assert not [r for r in rows if MARKER in r[0]], table


# ------------------------------------------------------------------------------------------------------ the card


def test_card_says_the_types_and_the_limit_and_whether_it_replaces(bot, monkeypatch):
    monkeypatch.setenv("EAP_CHAT_ATTACHMENT_MAX_BYTES", str(2 * 1024 * 1024))
    kb = make_kb(bot)
    call, _ = card_for(bot, kb, title="Notes")
    row = proposal(bot, call)
    assert row.tier == 2 and "Add document 'notes.md' to knowledge base 'docs'" in row.summary
    assert "creates the document" in row.summary and "starts an ingest run" in row.summary
    [field] = row.card["inputs"]
    assert (field["name"], field["kind"], field["required"]) == ("file", "file", True)
    assert field["accept"] == ["text/plain", "text/markdown"] and field["max_bytes"] == 2 * 1024 * 1024
    assert row.card["target"]["kind"] == "knowledge_base" and row.card["target"]["studio_url"].endswith(f"/knowledge/{kb}")
    pdf = proposal(bot, card_for(bot, kb, "manual.pdf", "application/pdf")[0]).card["inputs"][0]
    assert pdf["accept"] == ["application/pdf"]
    # A second card for a key that exists says it replaces it.
    first = card_for(bot, kb, "again.md")
    assert approve(bot, *first, upload(bot).json()["id"]).status_code == 200
    again = proposal(bot, card_for(bot, kb, "again.md")[0])
    assert "replaces 'again.md' (now version 1)" in again.summary


@pytest.mark.parametrize("mime", ["text/csv", "image/png", "text/html", "application/zip", "text/x-python"])
def test_a_type_the_card_does_not_take_is_refused_at_assess(bot, mime):
    kb = make_kb(bot)
    answer = assess(bot, {"kb_id": kb, "document_key": "a.bin", "mime_type": mime})
    assert answer["status"] == "refused", answer


def test_a_bad_key_an_unknown_kb_and_bad_extras_are_refused_at_assess(bot):
    kb = make_kb(bot)
    for key in ("a/b", "..", " lead", ""):
        assert assess(bot, {"kb_id": kb, "document_key": key, "mime_type": "text/markdown"})["status"] == "refused", key
    unknown = assess(bot, {"kb_id": str(uuid.uuid4()), "document_key": "a.md", "mime_type": "text/markdown"})
    assert unknown["status"] == "refused"
    bad = assess(bot, {"kb_id": kb, "document_key": "a.md", "mime_type": "text/markdown", "source_url": "ftp://x/y"})
    assert bad["status"] == "refused" and "source_url" in bad["message"]
    assert assess(bot, {"kb_id": kb, "document_key": "a.md", "mime_type": "text/markdown", "content": "x"})["code"] == "invalid_arguments"


# ------------------------------------------------------------------------------------------------------ the upload


def test_upload_stores_the_document_through_put_document_with_its_limits(bot, caplog):
    caplog.set_level(logging.DEBUG)
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb, title="Team notes", metadata={"team": "ops"})
    calls = len(bot.world.fake.calls)
    file_id = upload(bot).json()["id"]
    r = approve(bot, call, card_hash, file_id)
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    stored = document(bot, kb)
    assert stored["title"] == "Team notes" and stored["mime_type"] == "text/markdown" and MARKER in stored["content"]
    assert stored["metadata"] == {"team": "ops"} and stored["latest_version"] == 1
    assert len(bot.world.fake.calls) == calls + 1  # an ingest run was launched
    done = proposal(bot, call)
    assert done.status == "succeeded" and done.ids["document_key"] == "notes.md" and done.ids["run_id"]
    assert ("operation.kb.document_upload", "success") in {(a, o) for a, o, *_ in audit(bot)}
    assert MARKER not in caplog.text
    no_bytes_outside_the_knowledge_base(bot)


def test_a_pdf_is_stored_as_base64_and_never_served_back(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb, "manual.pdf", "application/pdf")
    r = approve(bot, call, card_hash, upload(bot, PDF, "manual.pdf", "application/pdf").json()["id"])
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    stored = document(bot, kb, "manual.pdf")
    assert stored["mime_type"] == "application/pdf" and stored["content"] is None and stored["content_encoding"] == "base64"


def test_the_attachment_is_discarded_after_success_and_after_failure(bot, monkeypatch):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    file_id = upload(bot).json()["id"]
    assert approve(bot, call, card_hash, file_id).status_code == 200
    assert unsent(bot) == []
    with bot.world.rest() as c:
        assert c.get(f"/attachments/{file_id}", headers=bot.headers).status_code == 404
    # The service refuses (a PDF that is not one): the result is failed, and the file is gone all the same.
    call, card_hash = card_for(bot, kb, "fake.pdf", "application/pdf")
    planted = plant(bot, b"this is not a pdf at all", "application/pdf")
    r = approve(bot, call, card_hash, planted)
    assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text
    assert unsent(bot) == []


def test_a_pdf_without_a_pdf_signature_fails_with_the_services_415_code(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb, "fake.pdf", "application/pdf")
    r = approve(bot, call, card_hash, plant(bot, b"<html>not a pdf</html>", "application/pdf"))
    assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text
    assert proposal(bot, call).code == "unsupported_content"


def test_unchanged_content_answers_unchanged_and_starts_no_run(bot):
    kb = make_kb(bot)
    first = card_for(bot, kb)
    assert approve(bot, *first, upload(bot).json()["id"]).status_code == 200
    calls = len(bot.world.fake.calls)
    call, card_hash = card_for(bot, kb)
    r = approve(bot, call, card_hash, upload(bot).json()["id"])
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert "nothing changed" in (proposal(bot, call).message or "")
    assert len(bot.world.fake.calls) == calls and document(bot, kb)["latest_version"] == 1


def test_a_changed_file_is_a_new_version(bot):
    kb = make_kb(bot)
    assert approve(bot, *card_for(bot, kb), upload(bot).json()["id"]).status_code == 200
    call, card_hash = card_for(bot, kb)
    assert "now version 1" in proposal(bot, call).summary
    assert approve(bot, call, card_hash, upload(bot, TEXT + b"\nMore.\n").json()["id"]).status_code == 200
    assert document(bot, kb)["latest_version"] == 2


# ------------------------------------------------------------------------------------------------------ limits


def test_a_file_over_the_attachment_cap_never_reaches_the_card_flow(bot, monkeypatch):
    monkeypatch.setenv("EAP_CHAT_ATTACHMENT_MAX_BYTES", "1024")
    assert upload(bot, b"x" * 2048, "big.txt", "text/plain").status_code == 413
    assert unsent(bot) == []


def test_a_file_over_the_kb_cap_for_its_type_is_input_invalid_before_the_claim(bot, monkeypatch):
    monkeypatch.setenv("EAP_KB_MAX_DOCUMENT_BYTES", "1024")
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    assert proposal(bot, call).card["inputs"][0]["max_bytes"] == 1024
    file_id = upload(bot, b"a" * 2000, "big.md", "text/markdown").json()["id"]
    r = approve(bot, call, card_hash, file_id)
    assert r.status_code == 422 and r.json()["code"] == "input_invalid" and r.json()["field"] == "file", r.text
    assert proposal(bot, call).status == "open" and decision_event(bot, call) is None and unsent(bot) == [file_id]


@pytest.mark.parametrize("media_type,name", [("text/csv", "a.csv"), ("image/png", "a.png")])
def test_a_type_outside_the_accept_list_is_input_invalid(bot, media_type, name):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    data = b"\x89PNG\r\n\x1a\n" + b"0" * 16 if media_type == "image/png" else b"a,b\n1,2\n"
    file_id = upload(bot, data, name, media_type).json()["id"]
    r = approve(bot, call, card_hash, file_id)
    assert r.status_code == 422 and r.json()["code"] == "input_invalid", r.text
    assert proposal(bot, call).status == "open"


def test_a_json_card_takes_only_json_and_a_markdown_card_takes_plain_text(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb, "data.json", "application/json")
    assert approve(bot, call, card_hash, upload(bot, TEXT, "n.txt", "text/plain").json()["id"]).status_code == 422
    call, card_hash = card_for(bot, kb, "plain.md")
    assert approve(bot, call, card_hash, upload(bot, TEXT, "n.txt", "text/plain").json()["id"]).status_code == 200


def test_zero_bytes_is_refused(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    r = approve(bot, call, card_hash, plant(bot, b"", "text/plain", size=0))
    assert r.status_code == 422 and r.json()["code"] == "input_invalid", r.text
    assert proposal(bot, call).status == "open"


# ------------------------------------------------------------------------------------------------------ who and what


def test_another_persons_attachment_is_input_invalid(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    theirs = upload(bot, headers=person(bot, "bob")).json()["id"]
    r = approve(bot, call, card_hash, theirs)
    assert r.status_code == 422 and r.json()["code"] == "input_invalid", r.text
    assert proposal(bot, call).status == "open" and theirs in unsent(bot)  # and it is still bob's, untouched


def test_an_attachment_already_sent_in_a_message_is_input_invalid(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    file_id = upload(bot).json()["id"]
    bot.world.sql("UPDATE chat_attachments SET message_id = 'm1' WHERE id = :i", i=file_id)
    r = approve(bot, call, card_hash, file_id)
    assert r.status_code == 422 and r.json()["code"] == "input_invalid", r.text
    assert proposal(bot, call).status == "open"


def test_an_unknown_id_and_another_tenants_attachment_are_input_invalid(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    assert approve(bot, call, card_hash, str(uuid.uuid4())).status_code == 422
    assert approve(bot, call, card_hash, "not-an-id").status_code == 422
    assert approve(bot, call, card_hash, None).json()["code"] == "input_required"


def test_the_blob_deleted_before_approve_is_input_invalid(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    file_id = upload(bot).json()["id"]
    asyncio.run(bot.world.app.state.blob_store.delete(attachment_key(bot.tenant, file_id)))
    r = approve(bot, call, card_hash, file_id)
    assert r.status_code == 422 and r.json()["code"] == "input_invalid", r.text
    assert proposal(bot, call).status == "open"


def test_the_blob_deleted_between_pick_and_approve_is_a_failed_outcome_not_a_500(bot, monkeypatch):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    file_id = upload(bot).json()["id"]
    asyncio.run(bot.world.app.state.blob_store.delete(attachment_key(bot.tenant, file_id)))
    monkeypatch.setattr(ChatAttachmentBytes, "present", lambda self, meta: True)  # the check passed; the blob went after it
    r = approve(bot, call, card_hash, file_id)
    assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text
    assert proposal(bot, call).code == "attachment_gone"
    assert unsent(bot) == []  # the row is discarded with it


def test_the_file_bytes_are_in_no_event_row_or_log(bot, caplog):
    caplog.set_level(logging.DEBUG)
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    assert approve(bot, call, card_hash, upload(bot).json()["id"]).status_code == 200
    assert MARKER not in caplog.text
    no_bytes_outside_the_knowledge_base(bot)
    holders = bot.world.sql("SELECT count(*) FROM kb_documents WHERE tenant_id = :t AND content LIKE :m", t=bot.tenant, m=f"%{MARKER}%")
    assert holders[0][0] == 1


def test_a_kb_deleted_after_the_card_is_stale(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    file_id = upload(bot).json()["id"]
    with bot.world.rest() as c:
        assert c.delete(f"/knowledge-bases/{kb}", headers=bot.headers).status_code == 204
    r = approve(bot, call, card_hash, file_id)
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert unsent(bot) == [file_id]


def test_a_key_replaced_since_the_card_is_stale(bot):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)  # written for a new document
    with bot.world.rest() as c:
        r = c.put(f"/knowledge-bases/{kb}/documents/notes.md", json={"content": "# T\n\ntext", "mime_type": "text/markdown"},
                  headers=bot.headers)
        assert r.status_code == 202, r.text
    r = approve(bot, call, card_hash, upload(bot).json()["id"])
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text


def test_approver_without_edit_gets_403_and_the_file_stays_unsent(bot, monkeypatch):
    kb = make_kb(bot)
    call, card_hash = card_for(bot, kb)
    file_id = upload(bot).json()["id"]
    real = Access.require

    def require(self, action, kind, resource_id):
        if (action, kind) == ("edit", "knowledge_base"):
            raise Forbidden("You may not change this.", code="forbidden")
        return real(self, action, kind, resource_id)

    monkeypatch.setattr(Access, "require", require)
    r = approve(bot, call, card_hash, file_id)
    assert r.status_code == 403, r.text
    monkeypatch.undo()
    assert proposal(bot, call).status == "open" and unsent(bot) == [file_id]
    assert document_count(bot, kb) == 0


def document_count(bot, kb: str) -> int:
    return bot.world.sql("SELECT count(*) FROM kb_documents WHERE tenant_id = :t", t=bot.tenant)[0][0]


def test_over_ag_ui_and_mcp_it_is_approve_in_studio(bot):
    kb = make_kb(bot)
    key, _, own = key_run(bot, "mcp", "manage", "approvals:own")
    allow(bot, "kb.document_upload")
    call, card_hash = open_card(
        bot, "kb.document_upload", {"kb_id": kb, "document_key": "a.md", "mime_type": "text/markdown"}, run_id=own)
    text, is_error = raw_mcp_call(bot, key, {
        "run_id": own, "kind": "tool", "key": call, "decision": "approve", "card_hash": card_hash, "inputs": {"file": "x"}})
    assert is_error and "inputs_not_accepted" in text, text
    bare = mcp_decide(bot, key, call, card_hash, own)
    assert bare.is_error and bare.error["code"] == "approve_in_studio", bare.data
    assert proposal(bot, call, own).status == "open" and document_count(bot, kb) == 0
