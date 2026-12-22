"""The worker's side of knowledge base originals: the blob store it was launched with, around the SQL of
`eap_run_store.kb_originals`. A document's original is binary by its MIME type's registered format."""

from __future__ import annotations

from functools import partial
from typing import Any

from sqlalchemy import Engine

from eap_blob_store.originals import content_bytes, content_text, read_original, write_original
from eap_run_store import kb_originals

from eap_worker.attachments import blob_store
from eap_worker.runtime import get_runtime


def is_binary(mime_type: str) -> bool:
    from eap_knowledge import UnsupportedMimeType
    from eap_knowledge.formats import format_for_mime

    try:
        return format_for_mime(mime_type).binary
    except UnsupportedMimeType:
        return False


def save_original(
    tenant_id: str, kb_id: str, content: str, binary: bool, *, engine: Engine | None = None,
    timeout: float | None = None,
) -> kb_originals.Original:
    """Register and write one original, for the move; the caller records it on the row."""
    write = partial(write_original, blob_store(), **({} if timeout is None else {"timeout": timeout}))
    return kb_originals.save_original(
        kb_originals.OriginalLedger(engine or get_runtime().engine), write,
        tenant_id, kb_id, content_bytes(content, binary=binary),
    )


def load_content(document: dict[str, Any]) -> dict[str, Any]:
    """Fill `content` of a document read with its content, from the blob store when the column is empty.
    Raises OriginalUnavailable, OriginalMissing or ForeignOriginalKey."""
    data = kb_originals.original_data(document, lambda *a: read_original(blob_store(), *a))
    if data is not None:
        document["content"] = content_text(data, binary=is_binary(document["mime_type"]))
    return document
