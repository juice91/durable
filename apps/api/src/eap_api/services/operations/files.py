"""The files an approver picks for an operation card (design: "Studio operations as cards", 4.6).

A file is uploaded first, through `POST /attachments`, as the approver's own unsent attachment: the card's `file` field carries only
its id. An operation reads the bytes once when it is approved and discards the attachment afterwards, whatever the outcome. The
entries see this port (`AttachmentBytes`), never a store or the blob store; the adapter that holds both is built in
`service_deps/operations.py`."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

import anyio.from_thread

from eap_blob_store import BlobNotFound, BlobStore
from eap_run_store.chat_attachments import ChatAttachmentStore, max_attachment_bytes

log = logging.getLogger("eap_api.operations.files")


class AttachmentGone(Exception):
    """The attachment's bytes are no longer in the blob store."""


@dataclass(frozen=True)
class PickedFile:
    """What an operation may know of the file: never where its bytes are kept."""

    id: str
    name: str
    media_type: str
    size: int
    storage_key: str


class AttachmentBytes(Protocol):
    def max_bytes(self) -> int:
        """The largest attachment the platform accepts (`EAP_CHAT_ATTACHMENT_MAX_BYTES`)."""
        ...

    def meta(self, tenant_id: str, attachment_id: str, created_by: str) -> PickedFile | None:
        """The approver's own attachment that no message has sent, else None (another person's, a sent one and an unknown id look alike)."""
        ...

    def present(self, meta: PickedFile) -> bool:
        """Whether the bytes are still in the blob store."""
        ...

    def read(self, meta: PickedFile) -> bytes:
        """The bytes (at most `meta.size`); AttachmentGone when they are not there."""
        ...

    def discard(self, tenant_id: str, attachment_id: str, created_by: str) -> None:
        """Remove the unsent attachment and its bytes. Nothing to do when it is gone or has been sent."""
        ...


class ChatAttachmentBytes:
    """`AttachmentBytes` over the chat attachment store and the app's blob store. Runs in a worker thread (the approve request's)."""

    def __init__(self, attachments: ChatAttachmentStore, blobs: BlobStore | None) -> None:
        self._attachments = attachments
        self._blobs = blobs

    def _store(self) -> BlobStore:
        if self._blobs is None:
            raise AttachmentGone("no blob store is configured")
        return self._blobs

    def max_bytes(self) -> int:
        return max_attachment_bytes()

    def meta(self, tenant_id: str, attachment_id: str, created_by: str) -> PickedFile | None:
        found = self._attachments.get(tenant_id, attachment_id)
        if found is None or found.created_by != created_by or found.message_id is not None:
            return None
        return PickedFile(found.id, found.name, found.media_type, found.size, found.storage_key)

    def present(self, meta: PickedFile) -> bool:
        try:
            return bool(anyio.from_thread.run(self._store().exists, meta.storage_key))
        except AttachmentGone:
            return False

    def read(self, meta: PickedFile) -> bytes:
        store = self._store()

        async def collect() -> bytes:
            data = bytearray()
            async for part in store.open(meta.storage_key):
                data += part
                if len(data) > meta.size:  # the row says how big it is: more is not the file that was checked
                    raise AttachmentGone("the stored file is larger than it was recorded")
            return bytes(data)

        try:
            return anyio.from_thread.run(collect)
        except BlobNotFound:
            raise AttachmentGone("the file is gone") from None

    def discard(self, tenant_id: str, attachment_id: str, created_by: str) -> None:
        blobs = self._blobs
        if blobs is None:
            return

        def remove_blob(key: str) -> None:  # runs in the thread that holds the row lock
            anyio.from_thread.run(blobs.delete, key)

        try:
            self._attachments.delete_unsent(tenant_id, attachment_id, created_by, remove_blob=remove_blob)
        except Exception:  # noqa: BLE001 - the change is made; an upload left behind is removed by the retention pass
            log.exception("could not discard an attachment after an operation card")


__all__ = ["AttachmentBytes", "AttachmentGone", "ChatAttachmentBytes", "PickedFile"]
