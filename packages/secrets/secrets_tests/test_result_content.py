"""An MCP result as stored and returned: redacted and bounded, with nothing of a secret left at the cut."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from eap_secrets.redaction import MAX_RESULT_CHARS, REDACTED, cut_redacted, result_content, secret_variants

LONG = "FAKE-" + "".join(f"{i:04x}" for i in range(150))  # 605 characters


def _result(structured=None, blocks=()):
    return SimpleNamespace(structured_content=structured, content=[SimpleNamespace(type="text", text=t) for t in blocks])


@pytest.mark.parametrize("back", [1, 7, 40, 260, 600])
@pytest.mark.parametrize("earlier", [0, 3], ids=["alone", "after-redactions"])
def test_a_long_secret_straddling_the_cut_leaves_no_part(back, earlier):
    variants = secret_variants([LONG])
    head = (LONG + " ") * earlier
    text = head + "y" * (MAX_RESULT_CHARS - len(head) - back) + LONG + "z" * 2000
    cut = cut_redacted(text, variants, MAX_RESULT_CHARS)
    assert len(cut) <= MAX_RESULT_CHARS
    assert LONG[:8] not in cut


def test_a_prefix_of_a_longer_text_drops_its_tail():
    variants = secret_variants([LONG])
    text = "ok " * 300 + LONG[:50]
    assert LONG[:8] not in cut_redacted(text, variants, 10_000, more=True)
    assert cut_redacted("abcdef", [], 3) == "abc"
    assert cut_redacted("abcdef", variants, 100) == "abcdef"


def test_result_content_shapes():
    variants = secret_variants([LONG])
    assert result_content(_result({"a": LONG}), variants) == {"a": REDACTED}
    assert result_content(_result(blocks=["one"]), variants) == "one"
    image = SimpleNamespace(structured_content=None, content=[SimpleNamespace(type="image")])
    assert result_content(image, variants) == [{"type": "image", "omitted": True}]
    big = result_content(_result(blocks=["y" * (MAX_RESULT_CHARS + 10)]), variants)
    assert big["truncated"] is True and len(big["text"]) <= MAX_RESULT_CHARS
