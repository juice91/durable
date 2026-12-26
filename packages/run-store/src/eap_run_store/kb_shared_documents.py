"""One knowledge-base document for one datasheet URL, however many parts of a source name it.

The document's key names the source, the relationship and the URL (the caller derives it); each part
keeps its own ledger row (`kb_entity_documents`) pointing at it, and the rows of one key hold the same
validators. A row's `queued_at` is when its bytes were last confirmed with the provider, which lets a
walk ask once for a sheet many parts share. The document goes when its last part goes.

Every write holds one advisory lock per knowledge base inside its transaction, so a sync linking a
part, a part letting go and the operator's merge (`eap_worker.kb_source_dedupe`) cannot interleave.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from eap_run_store.kb_ingest_handoff import ORPHAN_AFTER_SECONDS
from eap_run_store.knowledge import _IN_FLIGHT, _scrub_search_tester_runs
from eap_run_store.store import TERMINAL_RUN_STATUSES

# A document `d` an ingest run is working on: its first or newer version under a live run, or a
# re-ingest of the active one.
_WORKED_ON = (
    f"({_IN_FLIGHT} OR (d.status IN ('pending', 'ingesting') AND EXISTS (SELECT 1 FROM runs r"
    " WHERE r.tenant_id = d.tenant_id AND r.id = d.last_run_id"
    " AND r.status NOT IN ('completed', 'failed', 'needs_attention', 'skipped'))))"
)


@dataclass(frozen=True)
class SharedDocument:
    """What the ledger knows about the document of a key."""

    kb_document_id: str
    content_hash: str | None
    etag: str | None
    last_modified: str | None
    checked_at: datetime | None


@dataclass(frozen=True)
class Merge:
    """What `consolidate` did, or would do: documents found under the URL, documents deleted, parts pointed at
    the one that stays. `skipped`: `in_flight` or `none_ready` (nothing changed)."""

    copies: int = 0
    deleted: int = 0
    linked: int = 0
    skipped: str | None = None


class SharedDocumentStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @staticmethod
    def _lock(conn: Connection, tenant_id: str, kb_id: str) -> None:
        conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"kb_shared:{tenant_id}:{kb_id}"}
        )

    @staticmethod
    def _state(conn: Connection, tenant_id: str, kb_id: str, key: str) -> Any:
        return conn.execute(
            text(
                "SELECT d.id AS kb_document_id, l.content_hash, l.etag, l.last_modified, l.queued_at AS checked_at"
                " FROM kb_entity_documents l JOIN kb_documents d ON d.tenant_id = l.tenant_id"
                " AND d.kb_id = :kb AND d.document_key = l.document_key"
                " WHERE l.tenant_id = :t AND l.document_key = :k AND l.status = 'queued'"
                " ORDER BY l.queued_at DESC NULLS LAST LIMIT 1"
            ),
            {"t": tenant_id, "kb": kb_id, "k": key},
        ).first()

    def now(self) -> datetime:
        """The database's clock, which stamps `queued_at`."""
        with self._engine.connect() as conn:
            return conn.execute(text("SELECT now()")).scalar_one()

    def state(self, tenant_id: str, kb_id: str, key: str) -> SharedDocument | None:
        with self._engine.connect() as conn:
            row = self._state(conn, tenant_id, kb_id, key)
        return None if row is None else SharedDocument(str(row.kb_document_id), *row[1:])

    def confirm(
        self, tenant_id: str, kb_id: str, key: str, *, content_hash: str | None = None, etag: str | None = None,
        last_modified: str | None = None,
    ) -> None:
        """The stored bytes are current (now); with `content_hash`, they are these new ones, with these
        validators, for every part that shares the document."""
        changed = (
            ", content_hash = :h, etag = :etag, last_modified = :lm, status = 'queued', error_code = NULL"
            if content_hash is not None
            else ""
        )
        with self._engine.begin() as conn:
            self._lock(conn, tenant_id, kb_id)
            conn.execute(
                text(
                    f"UPDATE kb_entity_documents SET queued_at = now(){changed} WHERE tenant_id = :t"
                    " AND document_key = :k AND status <> 'removed' AND kb_document_id = (SELECT id FROM kb_documents"
                    " WHERE tenant_id = :t AND kb_id = :kb AND document_key = :k)"
                ),
                {"t": tenant_id, "kb": kb_id, "k": key, "h": content_hash, "etag": etag, "lm": last_modified},
            )

    def link(self, tenant_id: str, kb_id: str, entity_id: str, key: str, *, relationship: str, url: str) -> bool:
        """Point the part's ledger row at the key's document. False when there is no such document."""
        with self._engine.begin() as conn:
            self._lock(conn, tenant_id, kb_id)
            found = self._state(conn, tenant_id, kb_id, key)
            if found is None:
                return False
            self._insert_rows(conn, tenant_id, [entity_id], key, relationship, url, found)
        return True

    @staticmethod
    def _insert_rows(
        conn: Connection, tenant_id: str, entity_ids: Sequence[str], key: str, relationship: str, url: str, found: Any
    ) -> None:
        conn.execute(
            text(
                "INSERT INTO kb_entity_documents (tenant_id, entity_id, document_key, relationship, source_url,"
                " kb_document_id, content_hash, etag, last_modified, status, queued_at) VALUES (:t, :e, :k, :rel, :url,"
                " :doc, :h, :etag, :lm, 'queued', :at) ON CONFLICT (tenant_id, entity_id, document_key) DO UPDATE SET"
                " source_url = excluded.source_url, kb_document_id = excluded.kb_document_id,"
                " content_hash = excluded.content_hash, etag = excluded.etag, last_modified = excluded.last_modified,"
                " status = 'queued', error_code = NULL, queued_at = excluded.queued_at"
            ),
            [
                {"t": tenant_id, "e": e, "k": key, "rel": relationship, "url": url, "doc": found.kb_document_id,
                 "h": found.content_hash, "etag": found.etag, "lm": found.last_modified, "at": found.checked_at}
                for e in entity_ids
            ],
        )

    # -- letting go

    def release(self, tenant_id: str, kb_id: str, entity_id: str, key: str) -> None:
        """The part no longer has the document: its row is `removed`, and the document goes with its last part."""
        with self._engine.begin() as conn:
            self._lock(conn, tenant_id, kb_id)
            self._release(conn, tenant_id, kb_id, entity_id, key)

    def release_others(self, tenant_id: str, kb_id: str, entity_id: str, relationship: str, keep_key: str) -> None:
        """Release every other document the part had for this relationship (it moved to another URL, or an
        earlier sync stored its own copy)."""
        with self._engine.begin() as conn:
            self._lock(conn, tenant_id, kb_id)
            keys = conn.execute(
                text(
                    "SELECT document_key FROM kb_entity_documents WHERE tenant_id = :t AND entity_id = :e"
                    " AND relationship = :rel AND status <> 'removed' AND document_key <> :k ORDER BY document_key"
                ),
                {"t": tenant_id, "e": entity_id, "rel": relationship, "k": keep_key},
            ).scalars().all()
            for key in keys:
                self._release(conn, tenant_id, kb_id, entity_id, key)

    def _release(self, conn: Connection, tenant_id: str, kb_id: str, entity_id: str, key: str) -> None:
        params = {"t": tenant_id, "e": entity_id, "k": key, "kb": kb_id}
        conn.execute(
            text(
                "UPDATE kb_entity_documents SET status = 'removed', error_code = NULL"
                " WHERE tenant_id = :t AND entity_id = :e AND document_key = :k"
            ),
            params,
        )
        used = conn.execute(
            text(
                "SELECT 1 FROM kb_entity_documents WHERE tenant_id = :t AND document_key = :k"
                " AND status <> 'removed' LIMIT 1"
            ),
            params,
        ).first()
        if used is None:
            self._delete(conn, tenant_id, kb_id, key)

    @staticmethod
    def _delete(conn: Connection, tenant_id: str, kb_id: str, key: str) -> None:
        """As KnowledgeStore.delete_document, inside the caller's transaction."""
        row = conn.execute(
            text("DELETE FROM kb_documents WHERE tenant_id = :t AND kb_id = :kb AND document_key = :k RETURNING id"),
            {"t": tenant_id, "kb": kb_id, "k": key},
        ).first()
        if row is not None:
            _scrub_search_tester_runs(conn, tenant_id, kb_id, document_id=str(row.id))

    # -- merging the copies of one URL

    def document_urls(
        self, tenant_id: str, kb_id: str, source_id: str, relationships: Sequence[str]
    ) -> list[tuple[str, str]]:
        """Every (relationship, URL) the source holds a document for."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT DISTINCT l.relationship, d.source_url FROM kb_entities e"
                    " JOIN kb_entity_documents l ON l.tenant_id = e.tenant_id AND l.entity_id = e.id"
                    " JOIN kb_documents d ON d.tenant_id = l.tenant_id AND d.kb_id = :kb"
                    " AND d.document_key = l.document_key"
                    " WHERE e.tenant_id = :t AND e.source_id = :s AND l.relationship = ANY(:rel)"
                    " AND l.status <> 'removed' AND d.source_url IS NOT NULL ORDER BY 1, 2"
                ),
                {"t": tenant_id, "kb": kb_id, "s": source_id, "rel": list(relationships)},
            ).all()
        return [(r[0], r[1]) for r in rows]

    def consolidate(
        self, tenant_id: str, kb_id: str, source_id: str, relationship: str, url: str, key: str, *,
        apply: bool = True,
    ) -> Merge:
        """Keep ONE document for the URL, the newest ready one, under `key`, with its chunks and embeddings
        as they are; point every part's ledger row at it (also parts that found the knowledge base full)
        and delete the other copies. Nothing changes while an ingest works on a copy or none is ready.
        `apply=False`: count only. One transaction."""
        params: dict[str, Any] = {
            "t": tenant_id, "kb": kb_id, "s": source_id, "rel": relationship, "url": url, "k": key,
            "orphan": ORPHAN_AFTER_SECONDS,
        }
        with self._engine.begin() as conn:
            self._lock(conn, tenant_id, kb_id)
            docs = conn.execute(
                text(
                    f"SELECT d.id, d.document_key, d.status, {_WORKED_ON} AS busy FROM kb_documents d"
                    " WHERE d.tenant_id = :t AND d.kb_id = :kb AND d.source_url = :url AND (d.document_key = :k"
                    " OR d.document_key IN (SELECT l.document_key FROM kb_entity_documents l JOIN kb_entities e"
                    " ON e.tenant_id = l.tenant_id AND e.id = l.entity_id WHERE l.tenant_id = :t"
                    " AND e.source_id = :s AND l.relationship = :rel AND l.status <> 'removed'))"
                    " ORDER BY d.updated_at DESC, d.id FOR UPDATE OF d"
                ),
                params,
            ).all()
            if not docs:
                return Merge()
            if any(d.busy for d in docs):
                return Merge(len(docs), skipped="in_flight")
            winner = next((d for d in docs if d.status == "ready"), None)
            if winner is None:
                return Merge(len(docs), skipped="none_ready")
            params["keys"] = [d.document_key for d in docs]
            # The rows to repoint: of these documents, or refused for lack of room while naming this URL.
            moving = conn.execute(
                text(
                    "SELECT l.entity_id, l.document_key FROM kb_entity_documents l JOIN kb_entities e"
                    " ON e.tenant_id = l.tenant_id AND e.id = l.entity_id WHERE l.tenant_id = :t AND e.source_id = :s"
                    " AND l.relationship = :rel AND l.status <> 'removed' AND (l.document_key = ANY(:keys)"
                    " OR (l.status = 'failed' AND l.error_code = 'kb_capacity' AND l.source_url = :url))"
                ),
                params,
            ).all()
            entities = sorted({r.entity_id for r in moving if r.document_key != key})
            merge = Merge(len(docs), len(docs) - 1, len(entities))
            if not apply or (winner.document_key == key and not entities and len(docs) == 1):
                return merge
            newest = conn.execute(
                text(
                    "SELECT etag, last_modified, queued_at FROM kb_entity_documents WHERE tenant_id = :t"
                    " AND document_key = :w AND status = 'queued' ORDER BY queued_at DESC NULLS LAST LIMIT 1"
                ),
                {**params, "w": winner.document_key},
            ).first()
            content_hash = conn.execute(
                text("SELECT content_hash FROM kb_documents WHERE tenant_id = :t AND id = :id"),
                {**params, "id": winner.id},
            ).scalar_one()
            kept = _Kept(
                winner.id, content_hash, *(newest if newest is not None else (None, None, None))
            )
            move = [
                {"t": tenant_id, "e": r.entity_id, "k": r.document_key}
                for r in moving
                if r.document_key != key
            ]
            if move:
                conn.execute(
                    text(
                        "DELETE FROM kb_entity_documents WHERE tenant_id = :t AND entity_id = :e AND document_key = :k"
                    ),
                    move,
                )
            for doc in docs:
                if doc.id != winner.id:
                    self._delete(conn, tenant_id, kb_id, doc.document_key)
            if winner.document_key != key:
                kept_one = {"t": tenant_id, "id": winner.id}
                conn.execute(
                    text("UPDATE kb_documents SET metadata = metadata - 'external_id' WHERE tenant_id = :t AND id = :id"),
                    kept_one,
                )
                conn.execute(
                    text(
                        "UPDATE kb_chunks SET metadata = metadata - 'external_id'"
                        " WHERE tenant_id = :t AND document_id = :id"
                    ),
                    kept_one,
                )
                conn.execute(
                    text("UPDATE kb_documents SET document_key = :k WHERE tenant_id = :t AND id = :id"),
                    {**params, "id": winner.id},
                )
            if entities:
                self._insert_rows(conn, tenant_id, entities, key, relationship, url, kept)
        return merge

    def sync_running(self, tenant_id: str, source_id: str) -> bool:
        """A sync of the source has been recorded and its run has not ended."""
        with self._engine.connect() as conn:
            return conn.execute(
                text(
                    "SELECT 1 FROM kb_source_syncs s JOIN runs r ON r.tenant_id = s.tenant_id AND r.id = s.run_id"
                    " WHERE s.tenant_id = :t AND s.source_id = :s AND r.status <> ALL(:done) LIMIT 1"
                ),
                {"t": tenant_id, "s": source_id, "done": list(TERMINAL_RUN_STATUSES)},
            ).first() is not None


@dataclass(frozen=True)
class _Kept:
    kb_document_id: str
    content_hash: str | None
    etag: str | None
    last_modified: str | None
    checked_at: datetime | None


__all__ = ["Merge", "SharedDocument", "SharedDocumentStore"]
