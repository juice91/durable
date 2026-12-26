"""Knowledge base originals: the raw bytes of a document, in a `BlobStore`.

The API and the worker call these from synchronous code with their own store. Only bytes and keys are
handled here; which row names a key is `eap_run_store`'s. Error text is fixed: it names no key, path,
bucket, endpoint or credential (the cause is chained for the caller's log, which records its type).

`content` is what the knowledge base works with: the document's UTF-8 text, or base64 of a binary
document. The blob holds the raw bytes either way.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hashlib
from typing import Any, Coroutine

from eap_blob_store import BlobNotFound, BlobStore

__all__ = [
    "OriginalError",
    "OriginalMissing",
    "OriginalUnavailable",
    "content_bytes",
    "content_text",
    "delete_original",
    "read_original",
    "write_original",
]

TRANSFER_TIMEOUT_SECONDS = 120.0
DELETE_TIMEOUT_SECONDS = 30.0
_MEDIA_TYPE = "application/octet-stream"


class OriginalError(RuntimeError):
    code = "original_unavailable"
    message = "the document's original could not be read from or written to object storage; retry it"

    def __str__(self) -> str:
        return self.message  # no arguments: DBOS pickles a step's error


class OriginalUnavailable(OriginalError):
    """The store failed, timed out, or answered other bytes than were recorded."""


class OriginalMissing(OriginalError):
    """The store answered that there is no such blob."""

    code = "original_missing"
    message = "the document's original is not in object storage; delete the document and upload it again"


def content_bytes(content: str, *, binary: bool) -> bytes:
    return base64.b64decode(content, validate=True) if binary else content.encode("utf-8")


def content_text(data: bytes, *, binary: bool) -> str:
    return base64.b64encode(data).decode("ascii") if binary else data.decode("utf-8")


def _run(coro: Coroutine[Any, Any, Any], timeout: float) -> Any:
    """Run `coro` from synchronous code, inside a running event loop too."""

    async def bounded() -> Any:
        return await asyncio.wait_for(coro, timeout)

    try:
        asyncio.get_running_loop()
        running = True
    except RuntimeError:
        running = False
    if not running:  # outside the handler, so an error is not chained to the probe
        return asyncio.run(bounded())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, bounded()).result()


async def _once(data: bytes):
    yield data


def write_original(store: BlobStore, key: str, data: bytes, *, timeout: float = TRANSFER_TIMEOUT_SECONDS) -> None:
    try:
        _run(store.put(key, _once(data), len(data), _MEDIA_TYPE), timeout)
    except Exception as exc:
        raise OriginalUnavailable() from exc


def read_original(
    store: BlobStore, key: str, size: int, sha256: str, *, timeout: float = TRANSFER_TIMEOUT_SECONDS
) -> bytes:
    """The blob's bytes, checked against the size and SHA-256 the row records."""

    async def read() -> bytes:
        data = bytearray()
        async for part in store.open(key):
            data += part
            if len(data) > size:
                break
        return bytes(data)

    try:
        data = _run(read(), timeout)
    except BlobNotFound as exc:
        raise OriginalMissing() from exc
    except Exception as exc:
        raise OriginalUnavailable() from exc
    if len(data) != size or hashlib.sha256(data).hexdigest() != sha256:
        raise OriginalUnavailable()
    return data


def delete_original(store: BlobStore, key: str) -> None:
    try:
        _run(store.delete(key), DELETE_TIMEOUT_SECONDS)
    except Exception as exc:
        raise OriginalUnavailable() from exc
