"""A name with no Latin letters or digits gets an id from its digest. The digest names the definition and
protects nothing, and it never changes: the same name keeps the same stored id."""

from __future__ import annotations

import hashlib

from eap_schemas.architect import slugify


def test_the_id_of_a_name_is_the_stored_one_on_a_host_with_restricted_sha1(monkeypatch):
    real = hashlib.sha1

    def sha1(data=b"", *, usedforsecurity=True):
        if usedforsecurity:
            raise ValueError("SHA-1 is not available for security use")
        return real(data, usedforsecurity=False)

    monkeypatch.setattr(hashlib, "sha1", sha1)
    assert slugify(" 研究助理 ", "agent") == "agent-bca5"
    assert slugify("研究助理", "workflow") == "workflow-bca5"
