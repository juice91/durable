"""The tables of shared memory stores (migration 0064), and the one deletion of their records: a person's data.

Apart from `eap_run_store.shared_memory` so that `eap_run_store.memory` (whose forget-a-resource path runs the deletion
in its own transaction) can import it without a cycle."""

from __future__ import annotations

from datetime import datetime
from collections.abc import Sequence
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    column,
    literal_column,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from eap_run_store.knowledge import HNSW_DIMENSIONS, HNSW_EF_CONSTRUCTION, HNSW_M, KB_DIMENSIONS_CHECK
from eap_run_store.store import Base

RECORD_EMBEDDING_CHECK = "dimensions IN (768, 1024, 1536) AND public.vector_dims(embedding) = dimensions"
RECORD_SUPERSEDED_CHECK = "superseded_by IS NULL OR (invalidated_at IS NOT NULL AND superseded_by <> id)"
RECORD_WRITER_CHECK = "writer_kind IN ('agent', 'user', 'api_key')"
RECORD_TRUST_CHECK = "trust IN ('internal', 'external')"


def _created(name: str) -> Mapped[datetime]:
    return mapped_column(name, DateTime(timezone=True), nullable=False, server_default=text("now()"))


class SharedMemoryStoreModel(Base):
    __tablename__ = "memory_stores"

    id: Mapped[str] = mapped_column("id", PG_UUID(as_uuid=False), primary_key=True)
    tenant_id: Mapped[str] = mapped_column("tenant_id", String, nullable=False)
    name: Mapped[str] = mapped_column("name", String, nullable=False)
    description: Mapped[str | None] = mapped_column("description", Text, nullable=True)
    # Every record of the store is written with this model: set at creation, never changed.
    embedding_model: Mapped[str] = mapped_column("embedding_model", String, nullable=False)
    dimensions: Mapped[int] = mapped_column("dimensions", SmallInteger, nullable=False)
    archived: Mapped[bool] = mapped_column("archived", Boolean, nullable=False, server_default=text("false"))
    revision: Mapped[int] = mapped_column("revision", Integer, nullable=False, server_default=text("1"))
    created_by: Mapped[str | None] = mapped_column("created_by", String, nullable=True)
    created_at: Mapped[datetime] = _created("created_at")
    updated_at: Mapped[datetime] = _created("updated_at")

    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_memory_stores_tenant_id_id"),
        CheckConstraint(KB_DIMENSIONS_CHECK, name="ck_memory_stores_dimensions"),
        Index("uq_memory_stores_tenant_name", "tenant_id", "name", unique=True, postgresql_where=text("NOT archived")),
        Index("ix_memory_stores_tenant_updated", "tenant_id", "updated_at"),
    )


class SharedMemoryRecordModel(Base):
    __tablename__ = "memory_records"

    id: Mapped[str] = mapped_column(
        "id", PG_UUID(as_uuid=False), primary_key=True, server_default=text("gen_random_uuid()")
    )
    tenant_id: Mapped[str] = mapped_column("tenant_id", String, nullable=False)
    store_id: Mapped[str] = mapped_column("store_id", PG_UUID(as_uuid=False), nullable=False)
    subject: Mapped[str | None] = mapped_column("subject", String, nullable=True)
    content: Mapped[str] = mapped_column("content", Text, nullable=False)
    # Untyped vector (`public.vector` in the migration), as message_embeddings.embedding.
    embedding: Mapped[Any] = mapped_column("embedding", Vector(), nullable=False, deferred=True)
    dimensions: Mapped[int] = mapped_column("dimensions", SmallInteger, nullable=False)
    embedding_model: Mapped[str] = mapped_column("embedding_model", String, nullable=False)
    content_tsv: Mapped[Any] = mapped_column(
        "content_tsv", TSVECTOR, Computed("to_tsvector('english'::regconfig, content)", persisted=True),
        nullable=False, deferred=True,
    )
    valid_from: Mapped[datetime] = _created("valid_from")
    invalidated_at: Mapped[datetime | None] = mapped_column("invalidated_at", DateTime(timezone=True), nullable=True)
    superseded_by: Mapped[str | None] = mapped_column("superseded_by", PG_UUID(as_uuid=False), nullable=True)
    # Provenance, set by the application. Not foreign keys: it outlives runs and conversations.
    writer_kind: Mapped[str] = mapped_column("writer_kind", String, nullable=False)
    writer_id: Mapped[str] = mapped_column("writer_id", String, nullable=False)
    run_id: Mapped[str | None] = mapped_column("run_id", String, nullable=True)
    conversation_id: Mapped[str | None] = mapped_column("conversation_id", String, nullable=True)
    turn: Mapped[int | None] = mapped_column("turn", Integer, nullable=True)
    resource_id: Mapped[str | None] = mapped_column("resource_id", String, nullable=True)
    source: Mapped[dict] = mapped_column("source", JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    trust: Mapped[str] = mapped_column("trust", String, nullable=False, server_default=text("'internal'"))
    idempotency_key: Mapped[str] = mapped_column("idempotency_key", String, nullable=False)
    created_at: Mapped[datetime] = _created("created_at")

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "id", name="uq_memory_records_tenant_store_id"),
        UniqueConstraint("tenant_id", "store_id", "idempotency_key", name="uq_memory_records_idempotency"),
        ForeignKeyConstraint(
            ["tenant_id", "store_id"], ["memory_stores.tenant_id", "memory_stores.id"],
            name="fk_memory_records_tenant_store",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "store_id", "superseded_by"],
            ["memory_records.tenant_id", "memory_records.store_id", "memory_records.id"],
            name="fk_memory_records_superseded_by",
        ),
        CheckConstraint(RECORD_EMBEDDING_CHECK, name="ck_memory_records_embedding"),
        CheckConstraint(RECORD_SUPERSEDED_CHECK, name="ck_memory_records_superseded"),
        CheckConstraint(RECORD_WRITER_CHECK, name="ck_memory_records_writer"),
        CheckConstraint(RECORD_TRUST_CHECK, name="ck_memory_records_trust"),
        Index("ix_memory_records_store_created", "tenant_id", "store_id", "created_at", "id"),
        Index("ix_memory_records_store_subject", "tenant_id", "store_id", "subject"),
        Index("ix_memory_records_subject", "tenant_id", "subject"),
        Index("ix_memory_records_resource", "tenant_id", "resource_id"),
        Index("ix_memory_records_conversation", "tenant_id", "conversation_id"),
        Index("ix_memory_records_superseded_by", "tenant_id", "store_id", "superseded_by"),
        Index("ix_memory_records_content_tsv", "content_tsv", postgresql_using="gin"),
        *(
            Index(
                f"ix_memory_records_embedding_{dims}",
                literal_column(f"(embedding::public.vector({dims}))").label(f"embedding_{dims}"),
                postgresql_ops={f"embedding_{dims}": "public.vector_cosine_ops"},
                postgresql_using="hnsw",
                postgresql_with={"m": HNSW_M, "ef_construction": HNSW_EF_CONSTRUCTION},
                postgresql_where=column("dimensions") == literal_column(str(dims)),
            )
            for dims in HNSW_DIMENSIONS
        ),
    )


# The records that are a person's data: written from a run of one of their conversations, or about them.
_PERSON_RECORDS = text(
    "SELECT id FROM memory_records WHERE tenant_id = :t"
    " AND (resource_id = :res OR conversation_id = ANY(CAST(:convs AS text[])) OR subject = :res)"
    " AND (CAST(:agent AS text) IS NULL OR (writer_kind = 'agent' AND writer_id = CAST(:agent AS text)))"
    " ORDER BY id FOR UPDATE"
)


def delete_person_records(
    session, tenant_id: str, resource_id: str, conversation_ids: Sequence[str], *, agent_id: str | None = None
) -> list[str | None]:
    """Hard-delete the shared records whose provenance is `resource_id` or one of its conversations, or whose subject is
    `resource_id` (with `agent_id`, only the ones that agent wrote), in the caller's transaction. A record that a deleted
    one had superseded stays inactive; only its pointer is cleared. Returns, per deleted record, the id of the run that
    wrote it (None for a write outside a run): its workflow history holds the record's text."""
    ids = [str(r) for r in session.execute(
        _PERSON_RECORDS,
        {"t": tenant_id, "res": resource_id, "convs": list(conversation_ids), "agent": agent_id},
    ).scalars()]
    if not ids:
        return []
    params = {"t": tenant_id, "ids": ids}
    session.execute(
        text("UPDATE memory_records SET superseded_by = NULL"
             " WHERE tenant_id = :t AND superseded_by = ANY(CAST(:ids AS uuid[]))"),
        params,
    )
    return list(session.execute(
        text("DELETE FROM memory_records WHERE tenant_id = :t AND id = ANY(CAST(:ids AS uuid[])) RETURNING run_id"),
        params,
    ).scalars())
