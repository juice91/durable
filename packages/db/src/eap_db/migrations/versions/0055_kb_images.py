"""Images in knowledge bases (docs/knowledge/images.md).

Revision ID: 0055_kb_images
Revises: 0054_child_notices
Create Date: 2026-11-29 18:00:00

`kb_chunks.kind` (`text`, or `image`) and `kb_chunks.image` (an image chunk's record; its bytes are in the blob
store), `kb_documents.image_extraction` (which version had its images extracted, and with which setting), and a partial
index over image chunks. Expand only: every existing row is a text chunk, and a release before this one neither reads
nor writes the new columns. Downgrade deletes the image chunks (their blobs stay) and drops all of it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0055_kb_images"
down_revision: Union[str, Sequence[str], None] = "0054_child_notices"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("kb_chunks", sa.Column("kind", sa.String(), nullable=False, server_default=sa.text("'text'")))
    op.add_column("kb_chunks", sa.Column("image", JSONB(), nullable=True))
    op.add_column("kb_documents", sa.Column("image_extraction", JSONB(), nullable=True))
    op.create_index(
        "ix_kb_chunks_images", "kb_chunks", ["tenant_id", "kb_id", "generation"],
        postgresql_where=sa.text("kind = 'image'"),
    )


def downgrade() -> None:
    op.execute("DELETE FROM kb_chunks WHERE kind = 'image'")
    op.drop_index("ix_kb_chunks_images", table_name="kb_chunks")
    op.drop_column("kb_documents", "image_extraction")
    op.drop_column("kb_chunks", "image")
    op.drop_column("kb_chunks", "kind")
