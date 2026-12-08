"""Shared memory stores: all their SQL (docs/memory/shared-memory.md). Every query is filtered by tenant.

A store is a tenant resource; its records are append-only. A correction inserts a record and invalidates the one it
supersedes in one transaction; a forget sets `invalidated_at`; only the deletion of a person's data removes rows
(`shared_memory_tables.delete_person_records`). Writers of one record take `pg_advisory_xact_lock` on (tenant, store,
record): the lock belongs to the transaction, so it holds behind a pooler in transaction mode.

Recall is hybrid: nearest neighbours by embedding (with the exact fallback of `eap_run_store.ann`) and full-text rank,
merged by reciprocal rank fusion. The store never embeds and never redacts: the caller passes vectors and the text to
keep. It authorises nothing either: the caller passes the stores the reader may read."""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from eap_schemas.embedding_policy import parse_embedding_model_id
from eap_schemas.memory import MAX_SHARED_RECALL_K, MAX_SHARED_RECORD_BYTES

from eap_run_store.ann import EXACT_RECALL_MAX_ROWS, nearest_with_exact_fallback, set_hnsw_settings
from eap_run_store.cursor import RunCursor
from eap_run_store.knowledge import HNSW_DIMENSIONS, vector_literal
from eap_run_store.memory import MemoryEvent, _append_event
from eap_run_store.revisions import check_expected
from eap_run_store.store import RunNotFound, validate_resource_id

WRITER_KINDS = ("agent", "user", "api_key")
TRUST_LEVELS = ("internal", "external")
MAX_LIST_LIMIT = 200
MAX_QUERY_CHARS = 2_000
RRF_K = 60  # reciprocal rank fusion: score = sum over the two rankings of 1 / (RRF_K + rank)
MIN_CANDIDATES = 20  # how many hits each ranking contributes at least, before the merge
_UNSET: Any = object()
_MAX_PARENT_DEPTH = 32


class SharedMemoryStoreNotFound(LookupError):
    def __init__(self, store_id: str):
        super().__init__(store_id)
        self.store_id = store_id

    def __str__(self) -> str:
        return f"Memory store not found: {self.store_id}"


class SharedMemoryStoreNameConflict(Exception):
    def __init__(self, tenant_id: str, name: str):
        super().__init__(tenant_id, name)
        self.name = name

    def __str__(self) -> str:
        return f"A memory store named {self.name!r} already exists"


class SharedMemoryStoreArchived(Exception):
    def __init__(self, store_id: str):
        super().__init__(store_id)
        self.store_id = store_id

    def __str__(self) -> str:
        return f"Memory store {self.store_id} is archived"


class SharedMemoryRecordNotFound(LookupError):
    def __init__(self, record_id: str):
        super().__init__(record_id)
        self.record_id = record_id

    def __str__(self) -> str:
        return f"Memory record not found: {self.record_id}"


class SupersedeConflict(Exception):
    """The record to supersede is no longer active: someone else superseded it (`superseded_by`) or forgot it."""

    def __init__(self, record_id: str, superseded_by: str | None):
        super().__init__(record_id, superseded_by)
        self.record_id = record_id
        self.superseded_by = superseded_by

    def __str__(self) -> str:
        what = f"was already superseded by {self.superseded_by}" if self.superseded_by else "was forgotten"
        return f"Memory record {self.record_id} {what}"


@dataclass(frozen=True)
class RecordWriter:
    """Who writes: set by the application from the authenticated caller or the run, never by a model."""

    kind: str
    id: str


@dataclass(frozen=True)
class RecordWrite:
    record: dict[str, Any] | None  # None only when `skipped`
    created: bool
    superseded_id: str | None = None
    skipped: bool = False  # a late step of a turn whose person's data was forgotten: nothing was written


@dataclass(frozen=True)
class RecordForget:
    record: dict[str, Any]
    changed: bool


def _require_tenant(tenant_id: str) -> None:
    if not tenant_id:
        raise ValueError("tenant_id is required")


def _uuid(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def _store_id(value: Any) -> str:
    found = _uuid(value)
    if found is None:
        raise SharedMemoryStoreNotFound(str(value))
    return found


def _record_id(value: Any) -> str:
    found = _uuid(value)
    if found is None:
        raise SharedMemoryRecordNotFound(str(value))
    return found


def _require_dimensions(dimensions: int) -> int:
    if dimensions not in HNSW_DIMENSIONS:
        raise ValueError(f"dimensions must be one of {', '.join(map(str, HNSW_DIMENSIONS))}")
    return int(dimensions)


def _name(name: str) -> str:
    if not name or not name.strip():
        raise ValueError("name is required")
    return name.strip()


def _store_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("tenant_id", "name", "description", "embedding_model", "dimensions", "archived", "revision", "created_by",
            "created_at", "updated_at")
    return {"id": str(row["id"]), **{k: row[k] for k in keys}}


_RECORD_COLUMNS = (
    "id, store_id, subject, content, valid_from, invalidated_at, superseded_by, writer_kind, writer_id, run_id,"
    " conversation_id, turn, resource_id, source, trust, embedding_model, created_at"
)


def _record_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("subject", "content", "valid_from", "invalidated_at", "writer_kind", "writer_id", "run_id",
            "conversation_id", "turn", "resource_id", "source", "trust", "embedding_model", "created_at")
    superseded = row["superseded_by"]
    return {
        "id": str(row["id"]),
        "store_id": str(row["store_id"]),
        "superseded_by": None if superseded is None else str(superseded),
        "active": row["invalidated_at"] is None,
        **{k: row[k] for k in keys},
    }


def _lock_record(session, tenant_id: str, store_id: str, record_id: str) -> None:
    """The lock every change of one record takes first, until the transaction ends."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"eap.memory_record|{tenant_id}|{store_id}|{record_id}"},
    )


def _lock_store(session, tenant_id: str, store_id: str) -> Mapping[str, Any]:
    """The store, shared-locked: it cannot be archived or deleted before this transaction ends."""
    row = session.execute(
        text("SELECT * FROM memory_stores WHERE tenant_id = :t AND id = :s FOR SHARE"), {"t": tenant_id, "s": store_id}
    ).mappings().first()
    if row is None:
        session.rollback()
        raise SharedMemoryStoreNotFound(store_id)
    return row


def _record_row(session, tenant_id: str, store_id: str, record_id: str, *, lock: bool = False) -> Mapping[str, Any]:
    row = session.execute(
        text(f"SELECT {_RECORD_COLUMNS} FROM memory_records WHERE tenant_id = :t AND store_id = :s AND id = :r"
             + (" FOR UPDATE" if lock else "")),
        {"t": tenant_id, "s": store_id, "r": record_id},
    ).mappings().first()
    if row is None:
        session.rollback()
        raise SharedMemoryRecordNotFound(record_id)
    return row


def _written(session, tenant_id: str, store_id: str, idempotency_key: str) -> RecordWrite | None:
    """The write already made under this key, if any."""
    row = session.execute(
        text(f"SELECT {_RECORD_COLUMNS} FROM memory_records"
             " WHERE tenant_id = :t AND store_id = :s AND idempotency_key = :k"),
        {"t": tenant_id, "s": store_id, "k": idempotency_key},
    ).mappings().first()
    if row is None:
        return None
    superseded = session.execute(
        text("SELECT id FROM memory_records WHERE tenant_id = :t AND store_id = :s AND superseded_by = :r"),
        {"t": tenant_id, "s": store_id, "r": row["id"]},
    ).scalar_one_or_none()
    return RecordWrite(_record_dict(row), created=False, superseded_id=None if superseded is None else str(superseded))


@dataclass(frozen=True)
class _Provenance:
    conversation_id: str | None = None
    turn: int | None = None
    resource_id: str | None = None
    forgotten: bool = False


def _provenance(session, tenant_id: str, run_id: str | None, writer: RecordWriter) -> _Provenance:
    """Where a run's write comes from: the conversation, turn and resource of the run, or of its nearest parent that is
    a turn of a conversation. The run must be the tenant's and, for an agent writer, that agent's (RunNotFound). The
    conversation is locked KEY SHARE, so forget-a-resource either waits for this write or has set its watermark."""
    if run_id is None:
        return _Provenance()
    chain = session.execute(
        text(
            "WITH RECURSIVE chain AS ("
            " SELECT id, parent_run_id, conversation_id, turn, agent_id, 0 AS depth FROM runs"
            " WHERE tenant_id = :t AND id = :r"
            " UNION ALL SELECT p.id, p.parent_run_id, p.conversation_id, p.turn, p.agent_id, c.depth + 1"
            " FROM runs p JOIN chain c ON p.tenant_id = :t AND p.id = c.parent_run_id"
            " WHERE c.conversation_id IS NULL AND c.depth < :deep"
            ") SELECT conversation_id, turn, agent_id FROM chain ORDER BY depth"
        ),
        {"t": tenant_id, "r": run_id, "deep": _MAX_PARENT_DEPTH},
    ).all()
    if not chain or (writer.kind == "agent" and chain[0].agent_id != writer.id):
        session.rollback()
        raise RunNotFound(tenant_id, run_id)
    turn = next((r for r in chain if r.conversation_id is not None), None)
    if turn is None:
        return _Provenance()
    params = {"t": tenant_id, "c": turn.conversation_id}
    resource_id = session.execute(
        text("SELECT resource_id FROM conversations WHERE tenant_id = :t AND id = :c FOR KEY SHARE"), params
    ).scalar_one_or_none()
    forgotten = session.execute(
        text("SELECT forgotten_through_turn FROM memory_forget_watermarks WHERE tenant_id = :t AND conversation_id = :c"),
        params,
    ).scalar_one_or_none()
    return _Provenance(turn.conversation_id, turn.turn, resource_id, forgotten is not None and turn.turn <= forgotten)


# The two rankings of recall. `{dims}` is one of HNSW_DIMENSIONS (checked), inlined so that the partial index
# predicate and the index expression match.
_NEAR_WHERE = (
    " FROM memory_records m WHERE m.tenant_id = :t AND m.store_id = ANY(CAST(:stores AS uuid[]))"
    " AND m.invalidated_at IS NULL AND m.embedding_model = :model AND m.dimensions = {dims}"
)


_ABOUT = " AND m.subject = :subject"  # both rankings, when recall is narrowed to a subject


def _near_statements(dims: int, about: bool = False) -> tuple[str, str, str]:
    distance = f"(m.embedding::public.vector({dims})) OPERATOR(public.<=>) CAST(:q AS public.vector({dims}))"
    where = _NEAR_WHERE.format(dims=dims) + (_ABOUT if about else "")

    def query(order: str) -> str:
        return (f"SELECT * FROM (SELECT m.id, {distance} AS distance{where} ORDER BY {order} LIMIT :k) hits"
                " ORDER BY hits.distance, hits.id")

    # `+ 0` keeps the planner off the HNSW index: the exact variant sorts the scope.
    return query("distance"), query(f"({distance}) + 0, m.id"), f"SELECT count(*) FROM (SELECT 1{where} LIMIT :bound) found"


# Any of the query's words may match: plainto_tsquery joins them with AND, replaced here by OR.
def _text_rank(about: bool):
    return text(
        "SELECT m.id FROM memory_records m,"
        " (SELECT CAST(replace(CAST(plainto_tsquery('english'::regconfig, :q) AS text), ' & ', ' | ') AS tsquery) AS query) q"
        " WHERE m.tenant_id = :t AND m.store_id = ANY(CAST(:stores AS uuid[])) AND m.invalidated_at IS NULL"
        f" AND m.content_tsv @@ q.query{_ABOUT if about else ''}"
        " ORDER BY ts_rank_cd(m.content_tsv, q.query) DESC, m.created_at DESC, m.id LIMIT :n"
    )


class SharedMemoryStore:
    """Shared memory stores and their records. Tenant-scoped on every statement."""

    def __init__(self, engine: Engine):
        self.engine = engine
        self.Session = sessionmaker(engine)

    # ------------------------------------------------------------------------------------ stores

    def create(
        self, tenant_id: str, *, name: str, embedding_model: str, dimensions: int, description: str | None = None,
        created_by: str | None = None,
    ) -> dict[str, Any]:
        """Create a store. The caller has checked the embedding model against EmbeddingModelPolicy and takes
        `dimensions` from it; neither changes afterwards. Raises SharedMemoryStoreNameConflict for a name a live store
        of the tenant has."""
        _require_tenant(tenant_id)
        name = _name(name)
        parse_embedding_model_id(embedding_model)
        params = {
            "id": str(uuid.uuid4()), "t": tenant_id, "name": name, "description": description,
            "model": embedding_model, "dims": _require_dimensions(dimensions), "by": created_by,
        }
        with self.Session() as session:
            try:
                row = session.execute(
                    text("INSERT INTO memory_stores (id, tenant_id, name, description, embedding_model, dimensions,"
                         " created_by) VALUES (:id, :t, :name, :description, :model, :dims, :by) RETURNING *"),
                    params,
                ).mappings().one()
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                if "uq_memory_stores_tenant_name" in str(exc.orig):
                    raise SharedMemoryStoreNameConflict(tenant_id, name) from None
                raise
        return _store_dict(row)

    def get(self, tenant_id: str, store_id: str) -> dict[str, Any]:
        _require_tenant(tenant_id)
        sid = _store_id(store_id)
        with self.Session() as session:
            row = session.execute(
                text("SELECT * FROM memory_stores WHERE tenant_id = :t AND id = :s"), {"t": tenant_id, "s": sid}
            ).mappings().first()
        if row is None:
            raise SharedMemoryStoreNotFound(sid)
        return _store_dict(row)

    def list(
        self, tenant_id: str, *, include_archived: bool = False, ids: Collection[str] | None = None
    ) -> list[dict[str, Any]]:
        """The tenant's stores by name; `ids` narrows to those (an id that is no uuid matches nothing)."""
        _require_tenant(tenant_id)
        sql = "SELECT * FROM memory_stores WHERE tenant_id = :t"
        params: dict[str, Any] = {"t": tenant_id}
        if not include_archived:
            sql += " AND NOT archived"
        if ids is not None:
            sql += " AND id = ANY(CAST(:ids AS uuid[]))"
            params["ids"] = [found for found in map(_uuid, ids) if found is not None]
        with self.Session() as session:
            rows = session.execute(text(sql + " ORDER BY name, id"), params).mappings().all()
        return [_store_dict(r) for r in rows]

    def update(
        self, tenant_id: str, store_id: str, *, name: str | None = None, description: Any = _UNSET,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Rename and/or set the description (None clears it). RevisionMismatch when `expected_revision` is stale."""
        changes: dict[str, Any] = {}
        if name is not None:
            changes["name"] = _name(name)
        if description is not _UNSET:
            changes["description"] = description
        return self._change(tenant_id, store_id, changes, expected_revision)

    def archive(self, tenant_id: str, store_id: str, *, expected_revision: int | None = None) -> dict[str, Any]:
        """Archive the store: no run reads or writes it any more, and its name is free. Idempotent; records stay."""
        return self._change(tenant_id, store_id, {"archived": True}, expected_revision)

    def _change(
        self, tenant_id: str, store_id: str, changes: Mapping[str, Any], expected_revision: int | None
    ) -> dict[str, Any]:
        _require_tenant(tenant_id)
        sid = _store_id(store_id)
        params = {"t": tenant_id, "s": sid}
        with self.Session() as session:
            row = session.execute(
                text("SELECT * FROM memory_stores WHERE tenant_id = :t AND id = :s FOR UPDATE"), params
            ).mappings().first()
            if row is None:
                session.rollback()
                raise SharedMemoryStoreNotFound(sid)
            check_expected(row["revision"], expected_revision)
            if changes and not (changes == {"archived": True} and row["archived"]):
                # The column names are this module's own (never caller input).
                assignments = ", ".join(f"{column} = :new_{column}" for column in changes)
                try:
                    row = session.execute(
                        text(f"UPDATE memory_stores SET {assignments}, revision = revision + 1, updated_at = now()"
                             " WHERE tenant_id = :t AND id = :s RETURNING *"),
                        {**params, **{f"new_{k}": v for k, v in changes.items()}},
                    ).mappings().one()
                    session.commit()
                except IntegrityError as exc:
                    session.rollback()
                    if "uq_memory_stores_tenant_name" in str(exc.orig):
                        raise SharedMemoryStoreNameConflict(tenant_id, changes.get("name", "")) from None
                    raise
        return _store_dict(row)

    # ----------------------------------------------------------------------------------- records

    def remember(
        self,
        tenant_id: str,
        store_id: str,
        *,
        content: str,
        embedding: Sequence[float],
        embedding_model: str,
        writer: RecordWriter,
        idempotency_key: str,
        subject: str | None = None,
        supersedes: str | None = None,
        run_id: str | None = None,
        source: Mapping[str, Any] | None = None,
        trust: str = "internal",
        event: MemoryEvent | None = None,
    ) -> RecordWrite:
        """Append one record, once per `(store, idempotency_key)`: a repeated key returns the first write and changes
        nothing. With `supersedes`, the target (active, in this store) is invalidated and points at the new record, in
        the same transaction; SupersedeConflict when it is no longer active, SharedMemoryRecordNotFound when the store
        has no such record. `content` is stored as passed (the caller redacts). Provenance (conversation, turn,
        resource) is derived from `run_id`. `event` is appended in the same transaction with data `{action, store_id,
        record_id, superseded_id}`: ids only."""
        _require_tenant(tenant_id)
        sid = _store_id(store_id)
        if not content or not content.strip():
            raise ValueError("content is required")
        if len(content.encode()) > MAX_SHARED_RECORD_BYTES:
            raise ValueError(f"content is longer than {MAX_SHARED_RECORD_BYTES} bytes")
        validate_resource_id(subject)
        if writer.kind not in WRITER_KINDS or not writer.id:
            raise ValueError(f"writer kind must be one of {', '.join(WRITER_KINDS)}, with an id")
        if trust not in TRUST_LEVELS:
            raise ValueError(f"trust must be one of {', '.join(TRUST_LEVELS)}")
        if not idempotency_key:
            raise ValueError("idempotency_key is required")
        parse_embedding_model_id(embedding_model)
        dims = _require_dimensions(len(embedding))
        literal = vector_literal(embedding)
        target = None if supersedes is None else _record_id(supersedes)
        run = None if run_id is None else str(run_id)

        with self.Session() as session:
            if target is not None:
                _lock_record(session, tenant_id, sid, target)
            store = _lock_store(session, tenant_id, sid)
            replay = _written(session, tenant_id, sid, idempotency_key)
            if replay is not None:
                session.rollback()
                return replay
            if store["archived"]:
                session.rollback()
                raise SharedMemoryStoreArchived(sid)
            if (embedding_model, dims) != (store["embedding_model"], store["dimensions"]):
                session.rollback()
                raise ValueError("the embedding is not of the store's model and dimensions")
            origin = _provenance(session, tenant_id, run, writer)
            if origin.forgotten:
                session.rollback()
                return RecordWrite(None, created=False, skipped=True)
            if target is not None:
                found = _record_row(session, tenant_id, sid, target, lock=True)
                if found["invalidated_at"] is not None:
                    by = found["superseded_by"]
                    session.rollback()
                    raise SupersedeConflict(target, None if by is None else str(by))
            row = session.execute(
                text(
                    "INSERT INTO memory_records (tenant_id, store_id, subject, content, embedding, dimensions,"
                    " embedding_model, writer_kind, writer_id, run_id, conversation_id, turn, resource_id, source,"
                    " trust, idempotency_key) VALUES (:t, :s, :subject, :content, CAST(:e AS public.vector), :dims,"
                    " :model, :wk, :wi, :run, :conv, :turn, :res, CAST(:source AS jsonb), :trust, :key)"
                    " ON CONFLICT ON CONSTRAINT uq_memory_records_idempotency DO NOTHING"
                    f" RETURNING {_RECORD_COLUMNS}"
                ),
                {
                    "t": tenant_id, "s": sid, "subject": subject, "content": content, "e": literal, "dims": dims,
                    "model": embedding_model, "wk": writer.kind, "wi": writer.id, "run": run,
                    "conv": origin.conversation_id, "turn": origin.turn, "res": origin.resource_id,
                    "source": json.dumps(dict(source or {})), "trust": trust, "key": idempotency_key,
                },
            ).mappings().first()
            if row is None:  # the same key committed meanwhile
                replay = _written(session, tenant_id, sid, idempotency_key)
                session.rollback()
                if replay is None:
                    raise SharedMemoryStoreNotFound(sid)
                return replay
            if target is not None:
                session.execute(
                    text("UPDATE memory_records SET invalidated_at = now(), superseded_by = :new"
                         " WHERE tenant_id = :t AND store_id = :s AND id = :old"),
                    {"t": tenant_id, "s": sid, "old": target, "new": row["id"]},
                )
            _append_event(session, tenant_id, event, {
                "action": "created" if target is None else "superseded", "store_id": sid, "record_id": str(row["id"]),
                "superseded_id": target,
            })
            session.commit()
        return RecordWrite(_record_dict(row), created=True, superseded_id=target)

    def find_write(self, tenant_id: str, store_id: str, idempotency_key: str) -> RecordWrite | None:
        """The write made under this key, if any: a recovered step asks before it embeds again."""
        _require_tenant(tenant_id)
        sid = _store_id(store_id)
        with self.Session() as session:
            return _written(session, tenant_id, sid, idempotency_key)

    def forget_record(
        self, tenant_id: str, store_id: str, record_id: str, *, event: MemoryEvent | None = None
    ) -> RecordForget:
        """Leave a tombstone: the record is no longer recalled or superseded; its row stays. Idempotent (`changed` is
        False for a record that was inactive already). `event` is appended with data `{action, store_id, record_id}`."""
        _require_tenant(tenant_id)
        sid, rid = _store_id(store_id), _record_id(record_id)
        with self.Session() as session:
            _lock_record(session, tenant_id, sid, rid)
            _lock_store(session, tenant_id, sid)
            row = _record_row(session, tenant_id, sid, rid, lock=True)
            if row["invalidated_at"] is not None:
                session.rollback()
                return RecordForget(_record_dict(row), changed=False)
            row = session.execute(
                text("UPDATE memory_records SET invalidated_at = now()"
                     f" WHERE tenant_id = :t AND store_id = :s AND id = :r RETURNING {_RECORD_COLUMNS}"),
                {"t": tenant_id, "s": sid, "r": rid},
            ).mappings().one()
            _append_event(session, tenant_id, event, {"action": "forgotten", "store_id": sid, "record_id": rid})
            session.commit()
        return RecordForget(_record_dict(row), changed=True)

    def get_record(self, tenant_id: str, store_id: str, record_id: str) -> dict[str, Any]:
        _require_tenant(tenant_id)
        sid, rid = _uuid(store_id), _record_id(record_id)
        if sid is None:
            raise SharedMemoryRecordNotFound(rid)
        with self.Session() as session:
            return _record_dict(_record_row(session, tenant_id, sid, rid))

    def list_records(
        self, tenant_id: str, store_id: str, *, limit: int = 50, cursor: str | None = None,
        include_inactive: bool = False, subject: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One page of a store's records, newest first, and the cursor of the next page (None at the end). Raises
        InvalidRunCursor for a token this list did not issue."""
        self.get(tenant_id, store_id)
        size = max(1, min(int(limit), MAX_LIST_LIMIT))
        sql = f"SELECT {_RECORD_COLUMNS} FROM memory_records WHERE tenant_id = :t AND store_id = :s"
        params: dict[str, Any] = {"t": tenant_id, "s": _store_id(store_id), "n": size + 1}
        if not include_inactive:
            sql += " AND invalidated_at IS NULL"
        if subject is not None:
            sql += " AND subject = :subject"
            params["subject"] = validate_resource_id(subject)
        if cursor is not None:
            after = RunCursor.decode(cursor)
            sql += " AND (created_at, id) < (:after_at, CAST(:after_id AS uuid))"
            params |= {"after_at": after.created_at, "after_id": after.id}
        with self.Session() as session:
            rows = session.execute(text(sql + " ORDER BY created_at DESC, id DESC LIMIT :n"), params).mappings().all()
        page = [_record_dict(r) for r in rows[:size]]
        return page, RunCursor.after(page[-1]).encode() if len(rows) > size else None

    # ------------------------------------------------------------------------------------ recall

    def stores_with_records(
        self, tenant_id: str, store_ids: Collection[str], *, subject: str | None = None
    ) -> set[str]:
        """Which of these live stores hold an active record, about `subject` when one is given (a query is embedded
        only for those). Raises ValueError for a subject that is no subject key."""
        _require_tenant(tenant_id)
        ids = [found for found in map(_uuid, store_ids) if found is not None]
        about = None if subject is None else validate_resource_id(subject)
        with self.Session() as session:
            rows = session.execute(
                text("SELECT s.id FROM memory_stores s WHERE s.tenant_id = :t AND NOT s.archived"
                     " AND s.id = ANY(CAST(:ids AS uuid[])) AND EXISTS (SELECT 1 FROM memory_records r"
                     " WHERE r.tenant_id = s.tenant_id AND r.store_id = s.id AND r.invalidated_at IS NULL"
                     " AND (CAST(:subject AS text) IS NULL OR r.subject = :subject))"),
                {"t": tenant_id, "ids": ids, "subject": about},
            ).scalars().all()
        return {str(r) for r in rows}

    def active_records(self, tenant_id: str, store_id: str, record_ids: Collection[str]) -> dict[str, dict[str, Any]]:
        """Those of `record_ids` that are active records of the store, by id; every other id is left out."""
        _require_tenant(tenant_id)
        sid = _uuid(store_id)
        ids = [found for found in map(_uuid, record_ids) if found is not None]
        if sid is None or not ids:
            return {}
        with self.Session() as session:
            rows = session.execute(
                text(f"SELECT {_RECORD_COLUMNS} FROM memory_records WHERE tenant_id = :t AND store_id = :s"
                     " AND id = ANY(CAST(:ids AS uuid[])) AND invalidated_at IS NULL"),
                {"t": tenant_id, "s": sid, "ids": ids},
            ).mappings().all()
        return {str(r["id"]): _record_dict(r) for r in rows}

    def recall(
        self, tenant_id: str, store_ids: Collection[str], *, query: str, vectors: Mapping[str, Sequence[float]], k: int,
        subject: str | None = None,
    ) -> list[dict[str, Any]]:
        """The `k` best active records of the given stores (live ones of this tenant; the caller has authorised them).
        `vectors` is the query embedded per embedding model; a store whose model has none is searched by text only. Two
        rankings (nearest by cosine distance, per model; full-text rank over all) are merged by reciprocal rank fusion.
        `subject` narrows both rankings to records about it. Each hit is a record with `store_name`, `score` and
        `matched` (`semantic`, `text`)."""
        _require_tenant(tenant_id)
        if not query or not query.strip():
            raise ValueError("query is required")
        if not 1 <= int(k) <= MAX_SHARED_RECALL_K:
            raise ValueError(f"k must be between 1 and {MAX_SHARED_RECALL_K}")
        query = query[:MAX_QUERY_CHARS]
        if subject is not None:
            subject = validate_resource_id(subject)
        about = {} if subject is None else {"subject": subject}
        candidates = max(MIN_CANDIDATES, 4 * int(k))
        scores: dict[str, float] = {}
        matched: dict[str, list[str]] = {}

        def rank(kind: str, ids: Sequence[Any]) -> None:
            for position, found in enumerate(ids, start=1):
                key = str(found)
                scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + position)
                matched.setdefault(key, []).append(kind)

        with self.Session() as session:
            stores = session.execute(
                text("SELECT id, name, embedding_model, dimensions FROM memory_stores"
                     " WHERE tenant_id = :t AND NOT archived AND id = ANY(CAST(:ids AS uuid[]))"),
                {"t": tenant_id, "ids": [found for found in map(_uuid, store_ids) if found is not None]},
            ).all()
            if not stores:
                return []
            groups: dict[tuple[str, int], list[str]] = {}
            for store in stores:
                groups.setdefault((store.embedding_model, store.dimensions), []).append(str(store.id))
            nearest: list[tuple[float, str]] = []
            set_hnsw_settings(session, candidates)
            for (model, dims), ids in sorted(groups.items()):
                vector = vectors.get(model)
                if vector is None:
                    continue
                if len(vector) != _require_dimensions(dims):
                    raise ValueError(f"the query embedding of {model} must have {dims} dimensions")
                rows = nearest_with_exact_fallback(
                    session, _near_statements(dims, subject is not None),
                    {"t": tenant_id, "stores": ids, "model": model, "q": vector_literal(vector), "k": candidates, **about},
                    max_exact_rows=EXACT_RECALL_MAX_ROWS,
                )
                nearest += [(r["distance"], str(r["id"])) for r in rows]
            rank("semantic", [found for _distance, found in sorted(nearest)][:candidates])
            every = [str(s.id) for s in stores]
            lexical = {"t": tenant_id, "stores": every, "q": query, "n": candidates, **about}
            rank("text", session.execute(_text_rank(subject is not None), lexical).scalars().all())
            best = sorted(scores, key=lambda found: (-scores[found], found))[: int(k)]
            rows = session.execute(
                text(f"SELECT {_RECORD_COLUMNS} FROM memory_records"
                     " WHERE tenant_id = :t AND id = ANY(CAST(:ids AS uuid[])) AND invalidated_at IS NULL"),
                {"t": tenant_id, "ids": best},
            ).mappings().all()
            session.commit()
        names = {str(s.id): s.name for s in stores}
        found = {str(r["id"]): _record_dict(r) for r in rows}
        return [
            {**found[i], "store_name": names[found[i]["store_id"]], "score": scores[i], "matched": matched[i]}
            for i in best if i in found
        ]


__all__ = [
    "RecordForget", "RecordWrite", "RecordWriter", "SharedMemoryRecordNotFound", "SharedMemoryStore",
    "SharedMemoryStoreArchived", "SharedMemoryStoreNameConflict", "SharedMemoryStoreNotFound", "SupersedeConflict",
]
