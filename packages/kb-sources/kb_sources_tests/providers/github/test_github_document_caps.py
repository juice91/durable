"""The GitHub adapter's byte caps are the platform's configured document caps (EAP_KB_MAX_DOCUMENT_BYTES,
EAP_KB_MAX_STRUCTURED_BYTES, EAP_KB_MAX_BINARY_BYTES), the ones the knowledge base enforces."""

from __future__ import annotations

import pytest

from eap_kb_sources import DocumentPolicy
from eap_kb_sources.errors import RESPONSE_TOO_LARGE
from eap_kb_sources.providers.github import GithubRepositoryDocsAdapter
from eap_kb_sources.providers.github.fixtures import FakeGithub, sdk_like_repo

from .helpers import MemoryStore, make_adapter, walk_all

MIB = 1024 * 1024
CAPS = ("EAP_KB_MAX_DOCUMENT_BYTES", "EAP_KB_MAX_STRUCTURED_BYTES", "EAP_KB_MAX_BINARY_BYTES")


@pytest.fixture(autouse=True)
def default_caps(monkeypatch):
    for name in CAPS:
        monkeypatch.delenv(name, raising=False)


def synced(path: str, size: int, **config) -> bool:
    """Whether a full walk hands off a file of `size` bytes; a refused one is reported as over the cap."""
    repo = sdk_like_repo()
    repo.put(path, b"x" * size)
    repo.commit()
    store = MemoryStore()
    final, results = walk_all(make_adapter(FakeGithub(repo)), store, config={"include": [path], "exclude": [], **config})
    key = "source:s1:" + path.replace("/", "~")
    if key in store.docs:
        return True
    assert [e["code"] for r in results for e in r.errors if e.get("external_id") == path] == [RESPONSE_TOO_LARGE]
    return False


@pytest.mark.parametrize(("path", "variable", "default"), [
    ("docs/a.md", "EAP_KB_MAX_DOCUMENT_BYTES", 5 * MIB),
    ("docs/a.yaml", "EAP_KB_MAX_STRUCTURED_BYTES", 2 * MIB),
    ("docs/a.pdf", "EAP_KB_MAX_BINARY_BYTES", 25 * MIB),
])
def test_each_format_class_follows_its_configured_cap(monkeypatch, path, variable, default):
    assert synced(path, default)
    assert not synced(path, default + 1)
    monkeypatch.setenv(variable, str(default + MIB))
    assert synced(path, default + 1)
    monkeypatch.setenv(variable, "1000")
    assert synced(path, 1000) and not synced(path, 1001)


def test_a_structured_file_never_exceeds_the_text_cap(monkeypatch):
    monkeypatch.setenv("EAP_KB_MAX_DOCUMENT_BYTES", "1000")
    assert not synced("docs/a.json", 1001)


def test_the_source_max_bytes_lowers_a_cap_and_never_raises_it(monkeypatch):
    monkeypatch.setenv("EAP_KB_MAX_DOCUMENT_BYTES", "1000")
    assert not synced("docs/a.md", 501, max_bytes=500)
    assert not synced("docs/a.md", 1001, max_bytes=50 * MIB)


def test_a_source_may_name_a_max_bytes_up_to_the_largest_configurable_binary_cap(monkeypatch):
    # Independent of the caps in force, so lowering one never makes a stored source's configuration invalid.
    monkeypatch.setenv("EAP_KB_MAX_BINARY_BYTES", "1000")
    adapter = GithubRepositoryDocsAdapter()
    adapter.validate_config({"repository": "o/r", "include": ["a"], "max_bytes": 100 * MIB})
    with pytest.raises(ValueError, match="max_bytes"):
        adapter.validate_config({"repository": "o/r", "include": ["a"], "max_bytes": 100 * MIB + 1})


def test_the_hand_off_policy_admits_what_the_largest_cap_in_force_admits(monkeypatch):
    assert DocumentPolicy().max_bytes == DocumentPolicy.from_json({}).max_bytes == 25 * MIB
    monkeypatch.setenv("EAP_KB_MAX_BINARY_BYTES", str(40 * MIB))
    assert DocumentPolicy().max_bytes == DocumentPolicy.from_json({"max_bytes": 10**12}).max_bytes == 40 * MIB
    monkeypatch.setenv("EAP_KB_MAX_DOCUMENT_BYTES", str(60 * MIB))
    assert DocumentPolicy.from_json({}).max_bytes == 60 * MIB
    assert DocumentPolicy.from_json({"max_bytes": 1000}).max_bytes == 1000
