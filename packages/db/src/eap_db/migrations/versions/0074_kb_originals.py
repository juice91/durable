"""Knowledge base originals may live in the blob store (docs/knowledge/originals.md).

Revision ID: 0074_kb_originals
Revises: 0073_connection_services
Create Date: 2026-12-21 12:00:00

- `kb_documents.original_key`, `original_size`, `original_sha256` (all nullable) and `content` becomes nullable. No
  row changes and no table rewrite: rows, old and new, keep their original in `content` until
  `eap_worker.kb_originals_move` moves it.
- `ix_kb_documents_original_key`: the retention sweep asks which keys a row names.
- `kb_original_blobs`: every original blob key ever written, with the time the sweep first found no row naming it.
  No foreign key, so a deleted document or knowledge base leaves its keys to be swept.

The previous release keeps working on rows that hold `content`; it cannot read a moved document (its `content` is
NULL) until the deploy goes forward again.

Downgrade: refused while any document's original is only in the blob store.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0074_kb_originals"
down_revision: Union[str, Sequence[str], None] = "0073_connection_services"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "ix_kb_documents_original_key"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("kb_documents", sa.Column("original_key", sa.Text(), nullable=True))
    op.add_column("kb_documents", sa.Column("original_size", sa.BigInteger(), nullable=True))
    op.add_column("kb_documents", sa.Column("original_sha256", sa.Text(), nullable=True))
    op.alter_column("kb_documents", "content", existing_type=sa.Text(), nullable=True)
    # Built on a column that is all NULL, over a table of at most a few thousand rows.
    op.create_index(
        _INDEX, "kb_documents", ["tenant_id", "original_key"], postgresql_where=sa.text("original_key IS NOT NULL")
    )
    op.create_table(
        "kb_original_blobs",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("blob_key", sa.Text(), nullable=False),
        sa.Column("unnamed_since", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("tenant_id", "blob_key", name="pk_kb_original_blobs"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    moved = op.get_bind().execute(sa.text("SELECT count(*) FROM kb_documents WHERE content IS NULL")).scalar()
    if moved:
        raise RuntimeError(
            f"0074_kb_originals: the originals of {moved} document(s) are only in the blob store; "
            "they cannot be downgraded away"
        )
    op.drop_table("kb_original_blobs")
    op.drop_index(_INDEX, table_name="kb_documents")
    op.alter_column("kb_documents", "content", existing_type=sa.Text(), nullable=False)
    op.drop_column("kb_documents", "original_sha256")
    op.drop_column("kb_documents", "original_size")
    op.drop_column("kb_documents", "original_key")
