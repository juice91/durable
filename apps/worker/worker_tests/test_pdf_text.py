"""A PDF for a model that takes no PDF input: its text, extracted in the sandbox (the real child
process), capped and marked, becomes a text part of the prompt. No database."""

from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

import pytest
from pydantic_ai import BinaryContent, TextContent

from eap_schemas.settings import SettingError
from eap_worker import extract_sandbox
from eap_worker.attachments import AttachmentUnsupported, build_prompt
from eap_worker.pdf_text import extract_pdf_text

from worker_tests.test_chat_attachments import Files

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "packages" / "knowledge"))
from knowledge_tests.pdf_fixtures import body_lines, build_pdf  # noqa: E402

NO_PDF = {"image": False, "pdf": False, "source": "gateway"}
WITH_PDF = {"image": True, "pdf": True, "source": "static"}


@pytest.fixture(autouse=True)
def fresh_gate():
    extract_sandbox.reset_gate_for_tests()
    yield
    extract_sandbox.reset_gate_for_tests()


@pytest.fixture
def files(tmp_path) -> Files:
    return Files(tmp_path)


def extract(data: bytes, name: str = "report.pdf") -> dict:
    return asyncio.run(extract_pdf_text(name, data))


def three_pages() -> bytes:
    return build_pdf([body_lines(i) for i in range(3)])


def test_the_text_carries_the_filename_and_a_marker_per_page():
    result = extract(three_pages())
    assert result["status"] == "extracted" and result["reason"] is None
    assert (result["pages"], result["pages_read"], result["truncated"]) == (3, 3, False)
    text = result["text"]
    assert text.startswith("Attached file report.pdf (PDF, 3 pages; text extracted by the server):\n")
    for number in (1, 2, 3):
        assert f"\n[page {number}]\n{body_lines(number - 1)[0][0]}" in text
    assert result["chars"] == sum(len("\n".join(line for line, _ in body_lines(i))) for i in range(3))
    assert "cut" not in text


def test_the_character_cap_cuts_the_text_and_says_so(monkeypatch):
    monkeypatch.setenv("EAP_CHAT_PDF_TEXT_MAX_CHARS", "1000")
    result = extract(build_pdf([body_lines(i, 12) for i in range(3)]))
    assert result["status"] == "extracted" and result["truncated"] is True
    assert result["chars"] == 1000
    assert result["text"].endswith("[The text was cut here: only the first 1000 characters of the document's text are included.]")
    assert "[page 3]" not in result["text"]


def test_the_page_cap_reads_only_the_first_pages_and_says_so(monkeypatch):
    monkeypatch.setenv("EAP_CHAT_PDF_TEXT_MAX_PAGES", "2")
    result = extract(three_pages())
    assert (result["pages"], result["pages_read"], result["truncated"]) == (3, 2, True)
    assert "[page 2]" in result["text"] and "[page 3]" not in result["text"]
    assert result["text"].endswith("[Only the first 2 of 3 pages were read.]")


@pytest.mark.parametrize("name,value", [
    ("EAP_CHAT_PDF_TEXT_MAX_CHARS", "999"), ("EAP_CHAT_PDF_TEXT_MAX_CHARS", "500001"),
    ("EAP_CHAT_PDF_TEXT_MAX_PAGES", "0"), ("EAP_CHAT_PDF_TEXT_MAX_PAGES", "2001"),
])
def test_the_caps_have_bounds(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(SettingError, match=name):
        extract(three_pages())


def test_a_scanned_pdf_gives_a_note_not_text():
    result = extract(build_pdf([[], []], image_pages={0, 1}), "scan.pdf")
    assert (result["status"], result["reason"], result["chars"]) == ("no_text", "no_text_layer", 0)
    assert result["text"] == (
        "Attached file scan.pdf (PDF): no text could be read from it (up to its first 200 pages were looked at). "
        "It has no text layer (it looks scanned) and this server does not do OCR. If the answer needs its content, "
        "tell the user you could not read it."
    )


def test_a_scan_within_the_page_cap_says_only_those_pages_were_looked_at(monkeypatch):
    monkeypatch.setenv("EAP_CHAT_PDF_TEXT_MAX_PAGES", "1")
    result = extract(build_pdf([[], body_lines(1)], image_pages={0}), "mixed.pdf")
    assert result["status"] == "no_text"
    assert "up to its first 1 pages were looked at" in result["text"]


def test_scanned_pages_among_text_pages_are_named():
    result = extract(build_pdf([body_lines(0), [], body_lines(2)], image_pages={1}))
    assert result["status"] == "extracted"
    assert "[page 2]" not in result["text"]
    assert result["text"].endswith("[Pages with no text layer, not read (no OCR): 2.]")


@pytest.mark.parametrize("data,reason", [
    (b"%PDF-1.4 not really a pdf", "extract_failed"),
    (build_pdf([body_lines(0)], encrypt="secret-pw"), "document_encrypted"),
])
def test_a_pdf_that_cannot_be_read_gives_a_note_with_the_reason(data, reason):
    result = extract(data, "bad.pdf")
    assert (result["status"], result["reason"]) == ("unreadable", reason)
    assert result["text"].startswith("Attached file bad.pdf (PDF): it could not be read")


def test_the_platform_page_limit_still_applies(monkeypatch):
    monkeypatch.setenv("EAP_KB_MAX_PDF_PAGES", "2")
    result = extract(three_pages())
    assert (result["status"], result["reason"]) == ("unreadable", "extract_limit")


def test_extraction_runs_in_the_sandbox_with_the_page_cap(monkeypatch):
    seen = {}

    async def fake(extractor, content, **kwargs):
        seen.update(extractor=extractor, data=base64.b64decode(content), **kwargs)
        raise extract_sandbox.ExtractionFailed("extract_timeout")

    monkeypatch.setattr(extract_sandbox, "extract_in_sandbox", fake)
    assert extract(b"%PDF-x")["reason"] == "extract_timeout"
    assert seen == {"extractor": "pdf", "data": b"%PDF-x", "options": {"pdf_headings": "pages"}, "first_pages": 200}


# ------------------------------------------------------------------------------- build_prompt


def prompt_with(files, capabilities, pdf_text=None, model_id="litellm:m"):
    meta = files.meta("a.pdf", "application/pdf", b"%PDF-1 body")
    return asyncio.run(build_prompt("read", [meta], model_id, files.store, capabilities, pdf_text=pdf_text))


async def fake_pdf_text(meta):
    return f"Attached file {meta.name}: extracted"


def test_a_model_without_pdf_input_gets_the_extracted_text(files):
    prompt = prompt_with(files, NO_PDF, fake_pdf_text)
    assert prompt == ["read", TextContent(content="Attached file a.pdf: extracted", metadata={"attachment_id": "id-a.pdf"})]


def test_a_model_with_pdf_input_gets_the_pdf_itself(files):
    async def never(meta):
        raise AssertionError("not converted")

    part = prompt_with(files, WITH_PDF, never)[1]
    assert isinstance(part, BinaryContent) and part.data == b"%PDF-1 body" and part.media_type == "application/pdf"


def test_without_a_way_to_convert_the_pdf_is_still_refused(files):
    # A run recorded before the conversion existed replays as it ran.
    with pytest.raises(AttachmentUnsupported):
        prompt_with(files, NO_PDF)


def test_images_are_still_refused_for_a_model_without_image_input(files):
    meta = files.meta("a.png", "image/png", b"\x89PNG\r\n\x1a\n")
    with pytest.raises(AttachmentUnsupported):
        asyncio.run(build_prompt("x", [meta], "litellm:m", files.store, NO_PDF, pdf_text=fake_pdf_text))


@pytest.mark.parametrize("provider", ["litellm", "openai", "anthropic", "google", "bedrock"])
def test_a_run_without_a_recorded_decision_never_assumes_pdf_input(files, provider):
    assert isinstance(prompt_with(files, None, fake_pdf_text, f"{provider}:m")[1], TextContent)
