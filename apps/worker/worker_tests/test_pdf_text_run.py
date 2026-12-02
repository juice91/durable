"""A turn with a PDF attachment through the real workflow: the text is extracted in one DBOS step,
recorded once (a recovered run neither reads the file again nor changes the text), reported by an
`attachment_text` event with counts only, and never logged."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import uuid
from pathlib import Path

import pytest
from dbos import DBOSClient
from sqlalchemy import text

from eap_blob_store import FsBlobStore, attachment_key
from eap_run_store.ag_ui import AgUiStore
from eap_run_store.chat_attachments import ChatAttachmentStore
from eap_worker.attachments import configure_blob_store

from worker_tests.conftest import DBOS_DB_URL, enqueue_run, event_rows, ticket_spec, wait_terminal
from worker_tests.test_crash_recovery import APP_VERSION, WorkerProcess, _env, crash_schema  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "packages" / "knowledge"))
from knowledge_tests.pdf_fixtures import build_pdf  # noqa: E402

MARK = "zebraquartz"
LINES = [(f"{MARK} line {word} describes the reset sequence of the board.", 10) for word in
         ("alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet") * 3]
PDF = build_pdf([LINES])
NO_PDF = {"image": False, "pdf": False, "source": "assumed"}


@pytest.fixture
def blobs(tmp_path):
    store = FsBlobStore(tmp_path / "blobs")
    configure_blob_store(store)
    yield store, tmp_path / "blobs"
    configure_blob_store()


def make_turn(worker, tenant, store, data: bytes, capabilities: dict) -> tuple[uuid.UUID, uuid.UUID, str]:
    """What the API records for an AG-UI turn with one PDF: the run (with its capability decision),
    its AG-UI row, and the uploaded file linked to the user message."""
    run_id, agent_id, attachment_id = uuid.uuid4(), uuid.uuid4(), str(uuid.uuid4())
    key = attachment_key(tenant, attachment_id)

    async def chunks():
        yield data

    asyncio.run(store.put(key, chunks(), len(data), "application/pdf"))
    worker.run_store.create_run(tenant, agent_id, 1, "summarise it", run_id)
    with worker.engine.begin() as conn:
        conn.execute(text("UPDATE runs SET model_settings = CAST(:s AS jsonb) WHERE id = :r"),
                     {"s": json.dumps({"attachment_capabilities": capabilities}), "r": str(run_id)})
    AgUiStore(worker.engine).record_ag_ui_run(
        tenant, scope_kind="agent", scope_id=str(agent_id), external_thread_id="t", external_run_id=str(run_id),
        run_id=str(run_id), fingerprint="0" * 64, input_message_ids=["u1"],
    )
    files = ChatAttachmentStore(worker.engine)
    files.create(tenant, attachment_id=attachment_id, name="board.pdf", media_type="application/pdf", size=len(data),
                 sha256=hashlib.sha256(data).hexdigest(), storage_key=key, created_by="alice")
    files.link(tenant, [attachment_id], message_id="u1", run_id=str(run_id), created_by="alice")
    return run_id, agent_id, attachment_id


def prompt_content(engine, run) -> list:
    """The user prompt the run stored (`runs.messages`)."""
    with engine.connect() as conn:
        messages = conn.execute(text("SELECT messages FROM runs WHERE id = :r"), {"r": str(run["id"])}).scalar_one()
    return [p["content"] for m in messages if m["kind"] == "request"
            for p in m["parts"] if p["part_kind"] == "user-prompt"][0]


def start(client, worker, tenant, run_id, agent_id, app_version=None):
    enqueue_run(client, worker.run_store, tenant_id=tenant, spec=ticket_spec(tools=(), model="reader"),
                input_text="summarise it", app_version=app_version or worker.settings.app_version,
                run_id=run_id, agent_id=agent_id, create_row=False)


def test_a_pdf_reaches_a_model_without_pdf_input_as_text(worker, client, tenant, blobs, caplog):
    store, _ = blobs
    run_id, agent_id, attachment_id = make_turn(worker, tenant, store, PDF, NO_PDF)
    caplog.set_level("DEBUG")
    start(client, worker, tenant, run_id, agent_id)
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    question, document = prompt_content(worker.engine, run)
    assert question == "summarise it"
    assert document["kind"] == "text-content"
    assert document["content"].startswith("Attached file board.pdf (PDF, 1 page; text extracted by the server):\n[page 1]\n")
    assert LINES[-1][0] in document["content"]

    events = event_rows(worker.engine, run_id)
    assert [e[1] for e in events][:2] == ["start", f"attachment:{attachment_id}:text"]
    assert events[1][2] == "attachment_text"
    assert events[1][3] == {
        "attachment_id": attachment_id, "status": "extracted", "reason": None, "pages": 1, "pages_read": 1,
        "chars": sum(len(line) for line, _ in LINES) + len(LINES) - 1, "truncated": False,
    }
    assert MARK not in caplog.text


def test_a_scanned_pdf_completes_with_a_note_and_an_event(worker, client, tenant, blobs):
    store, _ = blobs
    run_id, agent_id, attachment_id = make_turn(worker, tenant, store, build_pdf([[]], image_pages={0}), NO_PDF)
    start(client, worker, tenant, run_id, agent_id)
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    assert "does not do OCR" in prompt_content(worker.engine, run)[1]["content"]
    event = next(e for e in event_rows(worker.engine, run_id) if e[2] == "attachment_text")
    assert (event[3]["status"], event[3]["reason"], event[3]["chars"]) == ("no_text", "no_text_layer", 0)


def test_a_model_with_pdf_input_still_gets_the_pdf_and_no_extraction(worker, client, tenant, blobs):
    store, _ = blobs
    run_id, agent_id, _ = make_turn(worker, tenant, store, PDF, {"image": True, "pdf": True, "source": "static"})
    start(client, worker, tenant, run_id, agent_id)
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed", run["error"]
    document = prompt_content(worker.engine, run)[1]
    assert document["kind"] == "binary" and document["media_type"] == "application/pdf"
    assert "attachment_text" not in [e[2] for e in event_rows(worker.engine, run_id)]


def test_a_recovered_run_replays_the_recorded_text(worker, tenant, crash_schema, tmp_path, blobs):  # noqa: F811
    store, root = blobs
    run_id, agent_id, attachment_id = make_turn(worker, tenant, store, PDF, NO_PDF)
    executor_id = f"pdf-crash-{uuid.uuid4().hex[:8]}"
    blob_env = {"EAP_BLOB_BACKEND": "fs", "EAP_BLOB_DIR": str(root)}
    first = WorkerProcess(_env(crash_schema, executor_id, EAP_CRASH_AT="model_request", **blob_env),
                          tmp_path / "worker1.log")
    second: WorkerProcess | None = None
    dbos: DBOSClient | None = None
    try:
        first.wait_ready()
        dbos = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=crash_schema)
        start(dbos, worker, tenant, run_id, agent_id, APP_VERSION)
        assert first.wait_exit() == 137, (tmp_path / "worker1.log").read_text()
        before = event_rows(worker.engine, run_id)
        assert [e[1] for e in before] == ["start", f"attachment:{attachment_id}:text"]

        # The file is gone and the cap is much smaller: only the recorded text can still be whole.
        asyncio.run(store.delete(attachment_key(tenant, attachment_id)))
        second = WorkerProcess(
            _env(crash_schema, executor_id, EAP_CHAT_PDF_TEXT_MAX_CHARS="1000", **blob_env), tmp_path / "worker2.log")
        run = wait_terminal(worker.run_store, tenant, run_id, timeout=90)
        assert run["status"] == "completed", (run["error"], (tmp_path / "worker2.log").read_text())
        document = prompt_content(worker.engine, run)[1]["content"]
        assert LINES[-1][0] in document and "cut" not in document
        events = event_rows(worker.engine, run_id)
        assert events[:2] == before
        assert [e[2] for e in events].count("attachment_text") == 1
        for log in ("worker1.log", "worker2.log"):
            assert MARK not in (tmp_path / log).read_text()
    finally:
        first.stop()
        if second is not None:
            second.stop()
        if dbos is not None:
            dbos.destroy()
