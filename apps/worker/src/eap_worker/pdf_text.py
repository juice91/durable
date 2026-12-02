"""A PDF attachment for a model that takes no PDF input: the server reads its text.

The text is extracted in the knowledge base ingest's sandbox child (eap_worker.extract_sandbox, with
the same EAP_KB_* limits and concurrency gate), one section per page, and rendered as one text part:
the file name, a `[page N]` marker before each page's text, and a note wherever something is missing
(cut at EAP_CHAT_PDF_TEXT_MAX_CHARS, only the first EAP_CHAT_PDF_TEXT_MAX_PAGES pages, pages without a
text layer). A PDF that yields no text (a scan; there is no OCR) or cannot be read gives a note
saying so instead of failing the run.

Durability: the DBOS step `eap.attachment_pdf_text` records the rendered text once, so a recovered run
gets the same text without reading the file again, whatever the caps are by then. The event that
follows (`attachment_text`, key `attachment:{id}:text`) carries a status, codes and counts only. The
text is never logged and no error carries it.
"""

from __future__ import annotations

import base64
from typing import Any

from dbos import DBOS

from eap_knowledge import ExtractionFailed
from eap_run_store import is_transient
from eap_run_store.chat_attachments import AttachmentMeta, ChatAttachmentStore
from eap_schemas import settings as platform_settings
from eap_worker import extract_sandbox
from eap_worker.attachments import AttachmentGone, blob_store, read_attachment
from eap_worker.db_retry import DB_STEP_RETRY
from eap_worker.runtime import get_runtime

MAX_CHARS_SETTING = "EAP_CHAT_PDF_TEXT_MAX_CHARS"
MAX_PAGES_SETTING = "EAP_CHAT_PDF_TEXT_MAX_PAGES"
EVENT_TYPE = "attachment_text"
MAX_LISTED_PAGES = 20
# Extraction codes meaning "the file was read and holds no text".
_NO_TEXT = {
    "no_text_layer": "It has no text layer (it looks scanned) and this server does not do OCR.",
    "no_extractable_text": "It holds no text.",
}
_UNREADABLE = {
    "document_encrypted": "it is password protected",
    "extract_limit": "it is over the server's limits for reading a PDF",
    "extract_timeout": "reading it took too long",
    "extract_memory": "reading it needed too much memory",
    "extract_output_too_large": "it holds more text than the server reads",
}
_TELL_THE_USER = "If the answer needs its content, tell the user you could not read it."


def _outcome(status: str, text: str, *, reason: str | None = None, pages: int | None = None,
             pages_read: int | None = None, chars: int = 0, truncated: bool = False) -> dict[str, Any]:
    return {
        "status": status, "reason": reason, "pages": pages, "pages_read": pages_read, "chars": chars,
        "truncated": truncated, "text": text,
    }


def _page_list(pages: list[int]) -> str:
    listed = ", ".join(str(p) for p in pages[:MAX_LISTED_PAGES])
    more = len(pages) - MAX_LISTED_PAGES
    return f"{listed} and {more} more" if more > 0 else listed


def _render(name: str, result: extract_sandbox.SandboxResult, max_pages: int, max_chars: int) -> dict[str, Any]:
    by_page: dict[int, list[str]] = {}
    for section in result.document.sections:
        body = "\n".join(part for part in (section.heading, section.text) if part)
        if body and section.page is not None:
            by_page.setdefault(section.page, []).append(body)
    total = result.pages or max(by_page, default=0)
    pages_read = min(total, max_pages)
    blocks: list[str] = []
    used, cut = 0, False
    for number in sorted(by_page):
        body = "\n".join(by_page[number])
        if used + len(body) > max_chars:
            cut = True
            body = body[: max_chars - used]
        if body:
            blocks.append(f"[page {number}]\n{body}")
            used += len(body)
        if cut:
            break
    notes: list[str] = []
    if cut:
        notes.append(f"[The text was cut here: only the first {max_chars} characters of the document's text are included.]")
    if pages_read < total:
        notes.append(f"[Only the first {pages_read} of {total} pages were read.]")
    unread = [p for p in result.image_only_pages if p not in by_page]
    if unread:
        notes.append(f"[Pages with no text layer, not read (no OCR): {_page_list(unread)}.]")
    header = f"Attached file {name} (PDF, {total} {'page' if total == 1 else 'pages'}; text extracted by the server):"
    return _outcome(
        "extracted", f"{header}\n" + "\n\n".join([*blocks, *notes]), pages=total, pages_read=pages_read, chars=used,
        truncated=cut or pages_read < total,
    )


async def extract_pdf_text(name: str, data: bytes) -> dict[str, Any]:
    """The rendered text of a PDF and what happened: {status: extracted | no_text | unreadable, reason,
    pages, pages_read, chars, truncated, text}. Raises SandboxSpawnFailed (transient), and SettingError
    for a cap out of its bounds."""
    max_chars = platform_settings.get(MAX_CHARS_SETTING)
    max_pages = platform_settings.get(MAX_PAGES_SETTING)
    try:
        result = await extract_sandbox.extract_in_sandbox(
            "pdf", base64.b64encode(data).decode("ascii"), options={"pdf_headings": "pages"}, first_pages=max_pages
        )
    except ExtractionFailed as exc:
        if exc.code in _NO_TEXT:
            return _outcome(
                "no_text",
                f"Attached file {name} (PDF): no text could be read from it (up to its first {max_pages} pages "
                f"were looked at). {_NO_TEXT[exc.code]} {_TELL_THE_USER}",
                reason=exc.code,
            )
        why = _UNREADABLE.get(exc.code, "it is damaged or not a readable PDF")
        return _outcome(
            "unreadable", f"Attached file {name} (PDF): it could not be read: {why}. {_TELL_THE_USER}", reason=exc.code
        )
    return _render(name, result, max_pages, max_chars)


def _transient(exc: BaseException) -> bool:
    return isinstance(exc, extract_sandbox.SandboxSpawnFailed) or is_transient(exc)


@DBOS.step(name="eap.attachment_pdf_text", **{**DB_STEP_RETRY, "should_retry": _transient})
async def attachment_pdf_text_step(tenant_id: str, attachment_id: str) -> dict[str, Any]:
    """Read the file and extract its text, once per run (see the module docstring)."""
    store = ChatAttachmentStore(get_runtime().engine)
    meta = store.get(tenant_id, attachment_id)
    if meta is None:
        raise AttachmentGone(attachment_id)
    return await extract_pdf_text(meta.name, await read_attachment(blob_store(), meta))


async def pdf_as_text(run_id: str, tenant_id: str, meta: AttachmentMeta) -> str:
    """Workflow code: the recorded text of one PDF attachment, with its `attachment_text` event."""
    from eap_worker.workflow import append_event_step  # workflow imports this module

    result = await attachment_pdf_text_step(tenant_id, meta.id)
    counts = {key: value for key, value in result.items() if key != "text"}
    await append_event_step(
        run_id, tenant_id, f"attachment:{meta.id}:text", EVENT_TYPE, {"attachment_id": meta.id, **counts}
    )
    return result["text"]
