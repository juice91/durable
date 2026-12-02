"""`first_pages`: a caller may read only the start of a PDF (chat attachments); the page count and the
hard page limit stay as they are."""

from __future__ import annotations

import pytest

from eap_knowledge import ExtractionFailed
from eap_knowledge.formats.pdf import extract_pdf
from eap_schemas.knowledge import ExtractConfig
from knowledge_tests.pdf_fixtures import body_lines, build_pdf

PAGES = ExtractConfig(pdf_headings="pages")


def test_only_the_first_pages_are_read_and_the_page_count_is_the_files():
    data = build_pdf([body_lines(i) for i in range(5)])
    out = extract_pdf(data, PAGES, first_pages=2)
    assert out.pages == 5
    assert [s.page for s in out.document.sections] == [1, 2]
    assert [s.page for s in extract_pdf(data, PAGES).document.sections] == [1, 2, 3, 4, 5]


def test_the_hard_page_limit_still_applies():
    data = build_pdf([body_lines(i) for i in range(3)])
    with pytest.raises(ExtractionFailed) as info:
        extract_pdf(data, PAGES, max_pages=2, first_pages=1)
    assert info.value.code == "extract_limit"


def test_images_on_pages_past_the_cut_are_not_reported():
    data = build_pdf([body_lines(0), [], []], image_pages={1, 2})
    assert extract_pdf(data, PAGES, first_pages=2).image_only_pages == (2,)
