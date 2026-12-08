"""Shared memory stores: a tenant resource that several agents read and write (docs/memory/shared-memory.md).

Revision ID: 0064_shared_memory
Revises: 0063_authz_link_outbox
Create Date: 2026-12-05 12:00:00

Expand only: two new tables, their indexes and the link-outbox triggers of the new resource kind. The previous release
does not read or write them.

`memory_stores` is the resource: a name unique among the tenant's live stores, the embedding model every record of it
is written with (set at creation), a revision for ETag/If-Match. `memory_records` is append-only: a correction inserts a
row and invalidates the one it supersedes, a forget sets `invalidated_at`; only the deletion of a person's data removes
rows. Embeddings are untyped `public.vector` with one partial HNSW index per allowed dimension, as `message_embeddings`;
`content_tsv` is the full-text side of recall. Provenance columns are not foreign keys: they outlive runs and
conversations. Downgrade drops the triggers and the two tables.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0064_shared_memory"
down_revision: Union[str, Sequence[str], None] = "0063_authz_link_outbox"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DIMENSIONS = (768, 1024, 1536)


def _timestamp(name: str, *, nullable: bool = False, now: bool = True) -> sa.Column:
    default = sa.text("now()") if now else None
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable, server_default=default)


def upgrade() -> None:
    op.create_table(
        "memory_stores",
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("embedding_model", sa.String(), nullable=False),
        sa.Column("dimensions", sa.SmallInteger(), nullable=False),
        sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_by", sa.String(), nullable=True),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("id", name="memory_stores_pkey"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_memory_stores_tenant_id_id"),
        sa.CheckConstraint("dimensions IN (768, 1024, 1536)", name="ck_memory_stores_dimensions"),
    )
    op.create_index(
        "uq_memory_stores_tenant_name", "memory_stores", ["tenant_id", "name"], unique=True,
        postgresql_where=sa.text("NOT archived"))
    op.create_index("ix_memory_stores_tenant_updated", "memory_stores", ["tenant_id", "updated_at"])

    op.create_table(
        "memory_records",
        sa.Column("id", postgresql.UUID(), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("store_id", postgresql.UUID(), nullable=False),
        sa.Column("subject", sa.String(), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("dimensions", sa.SmallInteger(), nullable=False),
        sa.Column("embedding_model", sa.String(), nullable=False),
        sa.Column(
            "content_tsv", postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('english'::regconfig, content)", persisted=True), nullable=False),
        _timestamp("valid_from"),
        _timestamp("invalidated_at", nullable=True, now=False),
        sa.Column("superseded_by", postgresql.UUID(), nullable=True),
        sa.Column("writer_kind", sa.String(), nullable=False),
        sa.Column("writer_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=True),
        sa.Column("conversation_id", sa.String(), nullable=True),
        sa.Column("turn", sa.Integer(), nullable=True),
        sa.Column("resource_id", sa.String(), nullable=True),
        sa.Column("source", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("trust", sa.String(), nullable=False, server_default=sa.text("'internal'")),
        sa.Column("idempotency_key", sa.String(), nullable=False),
        _timestamp("created_at"),
        sa.PrimaryKeyConstraint("id", name="memory_records_pkey"),
        sa.UniqueConstraint("tenant_id", "store_id", "id", name="uq_memory_records_tenant_store_id"),
        sa.UniqueConstraint("tenant_id", "store_id", "idempotency_key", name="uq_memory_records_idempotency"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "store_id"], ["memory_stores.tenant_id", "memory_stores.id"],
            name="fk_memory_records_tenant_store"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "store_id", "superseded_by"],
            ["memory_records.tenant_id", "memory_records.store_id", "memory_records.id"],
            name="fk_memory_records_superseded_by"),
        sa.CheckConstraint(
            "superseded_by IS NULL OR (invalidated_at IS NOT NULL AND superseded_by <> id)",
            name="ck_memory_records_superseded"),
        sa.CheckConstraint("writer_kind IN ('agent', 'user', 'api_key')", name="ck_memory_records_writer"),
        sa.CheckConstraint("trust IN ('internal', 'external')", name="ck_memory_records_trust"),
    )
    # The type lives in `public`, outside this schema's search_path (as kb_chunks.embedding).
    op.execute("ALTER TABLE memory_records ADD COLUMN embedding public.vector NOT NULL")
    op.create_check_constraint(
        "ck_memory_records_embedding", "memory_records",
        "dimensions IN (768, 1024, 1536) AND public.vector_dims(embedding) = dimensions")
    op.create_index(
        "ix_memory_records_store_created", "memory_records", ["tenant_id", "store_id", "created_at", "id"])
    op.create_index("ix_memory_records_store_subject", "memory_records", ["tenant_id", "store_id", "subject"])
    op.create_index("ix_memory_records_subject", "memory_records", ["tenant_id", "subject"])
    op.create_index("ix_memory_records_resource", "memory_records", ["tenant_id", "resource_id"])
    op.create_index("ix_memory_records_conversation", "memory_records", ["tenant_id", "conversation_id"])
    op.create_index("ix_memory_records_superseded_by", "memory_records", ["tenant_id", "store_id", "superseded_by"])
    op.create_index("ix_memory_records_content_tsv", "memory_records", ["content_tsv"], postgresql_using="gin")
    for dims in DIMENSIONS:
        op.execute(
            f"CREATE INDEX ix_memory_records_embedding_{dims} ON memory_records"
            f" USING hnsw ((embedding::public.vector({dims})) public.vector_cosine_ops)"
            f" WITH (m = 16, ef_construction = 64) WHERE dimensions = {dims}")

    call = "EXECUTE FUNCTION authz_link_outbox_record('memory_store', 'id')"
    op.execute(f"CREATE TRIGGER trg_authz_link_insert AFTER INSERT ON memory_stores FOR EACH ROW {call}")
    op.execute(f"CREATE TRIGGER trg_authz_link_delete AFTER DELETE ON memory_stores FOR EACH ROW {call}")
    op.execute(
        "CREATE TRIGGER trg_authz_link_rekey AFTER UPDATE OF tenant_id, id ON memory_stores FOR EACH ROW"
        f" WHEN (OLD.tenant_id IS DISTINCT FROM NEW.tenant_id OR OLD.id IS DISTINCT FROM NEW.id) {call}")


def downgrade() -> None:
    op.drop_table("memory_records")
    op.drop_table("memory_stores")  # drops its triggers
