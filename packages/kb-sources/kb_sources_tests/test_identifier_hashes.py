"""The SHA-1 digests in document keys name things and protect nothing: they work on a host that provides SHA-1
only for such uses (`usedforsecurity=False`), and they never change, because stored keys are compared with them."""

from __future__ import annotations

import hashlib

import pytest

from eap_kb_sources.adapter import MAX_DOCUMENT_KEY_CHARS, document_key


@pytest.fixture
def restricted_sha1(monkeypatch):
    real = hashlib.sha1

    def sha1(data=b"", *, usedforsecurity=True):
        if usedforsecurity:
            raise ValueError("SHA-1 is not available for security use")
        return real(data, usedforsecurity=False)

    monkeypatch.setattr(hashlib, "sha1", sha1)


def test_document_keys_are_the_stored_ones_on_a_restricted_host(restricted_sha1):
    url = "https://example.com/guide.pdf"
    assert document_key("s1", "product", "P-1", "guide", url) == "source:s1:product:P-1:guide:af22f0ba"
    long = document_key("s1", "product", "x" * 400, "guide", url)
    assert len(long) == MAX_DOCUMENT_KEY_CHARS
    assert long.endswith("~ad8eb843:guide:af22f0ba")
