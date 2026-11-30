"""Image extraction in the real sandbox child, and the kernel isolation of the rendering child
(docs/knowledge/images.md). No database."""

from __future__ import annotations

import asyncio
import base64
import socket
import sys
from pathlib import Path

import pytest

from eap_knowledge import ExtractionFailed, ExtractLimits
from eap_worker import extract_sandbox
from eap_worker.extract_sandbox import extract_images_in_sandbox, run_sandbox, sandbox_command

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "packages" / "knowledge"))
from knowledge_tests.pdf_fixtures import Picture, body_lines, build_pdf, pictures_pdf  # noqa: E402

LIMITS = ExtractLimits()
CAPTIONED = (["Figure 1. Functional block diagram"], [])


@pytest.fixture(autouse=True)
def fresh_gate():
    extract_sandbox.reset_gate_for_tests()
    yield
    extract_sandbox.reset_gate_for_tests()


def _extract(data: bytes, mode: str, **kwargs):
    return asyncio.run(extract_images_in_sandbox(
        base64.b64encode(data).decode(), mode=mode, max_images=8, max_total_bytes=10**7, limits=LIMITS, **kwargs
    ))


def _native(operation: str, path: str | None = None) -> dict:
    return asyncio.run(run_sandbox({"eap_test": "native", "arg": operation, "path": path}, LIMITS, render=True))


def test_only_a_rendering_child_gets_the_flag():
    assert "--render" in sandbox_command(LIMITS, render=True)
    assert "--render" not in sandbox_command(LIMITS)


def test_rasters_come_back_from_the_child():
    result = _extract(pictures_pdf([(["Figure 2. Layout"], [Picture(seed=4)])]), "embedded")
    (image,) = result.images
    assert image.data.startswith(b"\x89PNG") and (image.page, image.source) == (1, "embedded")
    assert (image.caption, image.bbox) == ("Figure 2. Layout", (72.0, 100.0, 172.0, 180.0))
    assert result.pages == 1 and result.warnings == ()


def test_a_captioned_page_is_rendered_by_pdfium_in_the_restricted_child():
    pdf = pictures_pdf([CAPTIONED, (["Plain prose about the supply and its decoupling capacitors."], [])])
    result = _extract(pdf, "pages")
    assert result.warnings == (), "isolation or PDFium is unavailable on this platform"
    (image,) = result.images
    assert (image.page, image.source, image.width, image.height) == (1, "page", 1224, 1584)
    assert image.data.startswith(b"\x89PNG")


def test_the_embedded_mode_never_renders():
    assert _extract(pictures_pdf([CAPTIONED]), "embedded").images == ()


def test_a_broken_file_is_an_extraction_failure():
    with pytest.raises(ExtractionFailed):
        _extract(b"%PDF-1.7\ngarbage", "pages")


def test_a_pdf_without_images_has_none():
    assert _extract(build_pdf([body_lines(0)]), "embedded").images == ()


def test_a_native_connection_from_the_rendering_child_fails():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        result = _native("socket")
    finally:
        server.close()
    assert result["restricted"] is True
    assert result["result"] < 0 and result["errno"] == 1  # EPERM from the kernel, not the audit hook


def test_a_native_file_write_from_the_rendering_child_fails(tmp_path):
    target = tmp_path / "written-natively"
    result = _native("write", str(target))
    assert result["restricted"] is True and result["result"] < 0 and result["errno"] == 1
    assert not target.exists()


def test_a_native_fork_from_the_rendering_child_fails():
    result = _native("fork")
    assert result["restricted"] is True and result["result"] < 0 and result["errno"] == 1


def test_a_child_without_the_flag_is_not_prepared_for_native_code():
    assert asyncio.run(run_sandbox({"eap_test": "native", "arg": "socket"}, LIMITS)) == {
        "ok": True, "restricted": False}
