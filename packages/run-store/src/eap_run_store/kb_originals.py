"""Where a knowledge base document's original lives: SQL only.

A `kb_documents` row holds its original in `content`. The operator's move (`eap_worker.kb_originals_move`) puts the
bytes in the blob store under a content-addressed key (`eap_schemas.knowledge.original_blob_key`) and leaves the key,
size and SHA-256 on the row instead. A write of new content clears them (`KnowledgeStore.put_document`).
This module does no blob I/O: callers pass the write, read and delete (`eap_blob_store.originals`).

Order of a move: the key is registered in the ledger `kb_original_blobs` (committed), then the blob is written,
then the row names it. A failure between leaves a registered blob without a row, never the reverse.

Deletion is mark and sweep over the ledger, so every way a row can go (a delete, a replaced version, a cascade)
is covered without hooking it: a key no row names is marked with the time, a key named again is unmarked, and a
key unnamed for longer than the retention is deleted, holding its ledger row's lock, which a new write of the
same key waits for. The blob store is never listed.

A reader takes the column when it is not NULL, else the blob: a previous release that re-uploads a moved document
writes `content` and leaves the old key on the row, and its content is the newer one.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Engine, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from eap_run_store.store import Base
from eap_schemas.knowledge import original_blob_key

WriteBlob = Callable[[str, bytes], Any]
ReadBlob = Callable[[str, int, str], bytes]  # key, size, sha256
DeleteBlob = Callable[[str], Any]

_NAMED = "EXISTS (SELECT 1 FROM kb_documents d WHERE d.tenant_id = l.tenant_id AND d.original_key = l.blob_key)"


class KbOriginalBlobModel(Base):
    __tablename__ = "kb_original_blobs"

    tenant_id: Mapped[str] = mapped_column("tenant_id", String, primary_key=True)
    blob_key: Mapped[str] = mapped_column("blob_key", Text, primary_key=True)
    unnamed_since: Mapped[datetime | None] = mapped_column("unnamed_since", DateTime(timezone=True), nullable=True)


class ForeignOriginalKey(RuntimeError):
    """A row's key is not the one its tenant, knowledge base and hash make: it is never read."""

    code = "original_missing"

    def __init__(self) -> None:
        super().__init__("the document's original key is not its own")


@dataclass(frozen=True)
class Original:
    """What a row records of an original in the blob store."""

    key: str
    size: int
    sha256: str


def original_of(tenant_id: str, kb_id: str, data: bytes) -> Original:
    digest = hashlib.sha256(data).hexdigest()
    return Original(original_blob_key(tenant_id, str(kb_id), digest), len(data), digest)


def save_original(
    ledger: "OriginalLedger", write: WriteBlob, tenant_id: str, kb_id: str, data: bytes
) -> Original:
    """Register the key, then write the blob. The caller then names the result on the row."""
    original = original_of(tenant_id, kb_id, data)
    ledger.claim(tenant_id, original.key)
    write(original.key, data)
    return original


def original_data(document: dict[str, Any], read: ReadBlob | None) -> bytes | None:
    """The original's bytes of a document read with its content, or None when `content` holds it."""
    if document.get("content") is not None:
        return None
    expected = original_blob_key(document["tenant_id"], document["kb_id"], document["original_sha256"])
    if document["original_key"] != expected or read is None:
        raise ForeignOriginalKey()
    return read(expected, int(document["original_size"]), document["original_sha256"])


class OriginalLedger:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def claim(self, tenant_id: str, key: str) -> None:
        """Register `key` as wanted now. Waits for a sweep that is deleting it, so the write after this call
        cannot be undone by it, and restarts the retention of a key about to go."""
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO kb_original_blobs (tenant_id, blob_key) VALUES (:t, :k)"
                    " ON CONFLICT (tenant_id, blob_key) DO UPDATE SET unnamed_since = NULL"
                ),
                {"t": tenant_id, "k": key},
            )

    def mark(self, now: datetime) -> tuple[int, int]:
        """(keys newly found without a row, marked keys a row names again)."""
        with self.engine.begin() as conn:
            unnamed = conn.execute(
                text(
                    "UPDATE kb_original_blobs l SET unnamed_since = :now"
                    f" WHERE l.unnamed_since IS NULL AND NOT {_NAMED}"
                ),
                {"now": now},
            ).rowcount
            named = conn.execute(
                text(
                    "UPDATE kb_original_blobs l SET unnamed_since = NULL"
                    f" WHERE l.unnamed_since IS NOT NULL AND {_NAMED}"
                )
            ).rowcount
        return unnamed, named

    def expired(
        self, cutoff: datetime, *, limit: int, after: tuple[str, str, datetime] | None = None
    ) -> list[tuple[str, str, datetime]]:
        """(tenant, key, unnamed since) of keys unnamed since before `cutoff`, oldest first. `after` is the
        last row of the previous page."""
        params: dict[str, Any] = {"cutoff": cutoff, "limit": int(limit)}
        condition = ""
        if after is not None:
            condition = " AND (unnamed_since, tenant_id, blob_key) > (:since, :t, :k)"
            params.update(t=after[0], k=after[1], since=after[2])
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT tenant_id, blob_key, unnamed_since FROM kb_original_blobs"
                    f" WHERE unnamed_since < :cutoff{condition}"
                    " ORDER BY unnamed_since, tenant_id, blob_key LIMIT :limit"
                ),
                params,
            ).all()
        return [(r.tenant_id, r.blob_key, r.unnamed_since) for r in rows]

    def delete_expired(self, tenant_id: str, key: str, cutoff: datetime, delete: DeleteBlob) -> str:
        """Delete one blob and its ledger row, in one transaction holding the row's lock: 'deleted', 'named'
        (a row names it again, so it is unmarked) or 'skipped' (claimed or being handled meanwhile). An
        error of `delete` leaves the ledger row for a later run and is raised."""
        params = {"t": tenant_id, "k": key, "cutoff": cutoff}
        with self.engine.begin() as conn:
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            row = conn.execute(
                text(
                    f"SELECT {_NAMED} AS named FROM kb_original_blobs l WHERE l.tenant_id = :t AND l.blob_key = :k"
                    " AND l.unnamed_since < :cutoff FOR UPDATE SKIP LOCKED"
                ),
                params,
            ).first()
            if row is None:
                return "skipped"
            if row.named:
                conn.execute(
                    text("UPDATE kb_original_blobs SET unnamed_since = NULL WHERE tenant_id = :t AND blob_key = :k"),
                    params,
                )
                return "named"
            delete(key)
            conn.execute(text("DELETE FROM kb_original_blobs WHERE tenant_id = :t AND blob_key = :k"), params)
        return "deleted"
