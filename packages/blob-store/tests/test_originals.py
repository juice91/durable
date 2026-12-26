"""Knowledge base originals in the blob store: bytes in, the same bytes out, or a named failure."""

from __future__ import annotations

import base64
import hashlib

import pytest

from eap_blob_store import FsBlobStore
from eap_blob_store.originals import (
    OriginalMissing, OriginalUnavailable, content_bytes, content_text, delete_original, read_original, write_original,
)

KEY = "kb-originals/t/kb/abc"
DATA = b"%PDF-1.7 \x00\x01 original"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_binary_content_is_stored_raw_and_reads_back_as_the_same_base64(tmp_path):
    store = FsBlobStore(tmp_path)
    content = base64.b64encode(DATA).decode()
    assert content_bytes(content, binary=True) == DATA
    write_original(store, KEY, DATA)
    assert (tmp_path / KEY).read_bytes() == DATA  # raw, not base64
    assert content_text(read_original(store, KEY, len(DATA), sha(DATA)), binary=True) == content


def test_text_content_is_utf8(tmp_path):
    assert content_text(content_bytes("héllo\n", binary=False), binary=False) == "héllo\n"


def test_a_missing_blob_is_original_missing(tmp_path):
    with pytest.raises(OriginalMissing) as raised:
        read_original(FsBlobStore(tmp_path), KEY, 3, sha(b"abc"))
    assert raised.value.code == "original_missing"


def test_other_bytes_than_recorded_are_refused(tmp_path):
    store = FsBlobStore(tmp_path)
    write_original(store, KEY, b"xyz")
    with pytest.raises(OriginalUnavailable):
        read_original(store, KEY, 3, sha(b"abc"))


def test_a_directory_that_cannot_be_written_is_original_unavailable_and_names_no_path(tmp_path):
    blocker = tmp_path / "file-not-a-directory"
    blocker.write_text("x")
    with pytest.raises(OriginalUnavailable) as raised:
        write_original(FsBlobStore(blocker), KEY, DATA)
    assert raised.value.code == "original_unavailable"
    assert str(tmp_path) not in str(raised.value)


def test_delete_is_idempotent(tmp_path):
    store = FsBlobStore(tmp_path)
    write_original(store, KEY, DATA)
    delete_original(store, KEY)
    delete_original(store, KEY)
    assert not (tmp_path / KEY).exists()


def test_the_helpers_work_inside_a_running_event_loop(tmp_path):
    import asyncio

    async def body():
        store = FsBlobStore(tmp_path)
        write_original(store, KEY, DATA)
        return read_original(store, KEY, len(DATA), sha(DATA))

    assert asyncio.run(body()) == DATA


@pytest.mark.parametrize("error", [OriginalMissing, OriginalUnavailable])
def test_the_errors_survive_pickling(error):
    import pickle

    again = pickle.loads(pickle.dumps(error()))
    assert type(again) is error and str(again) == error.message
