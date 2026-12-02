"""Workflow import preview sessions (docs/workflows/import.md).

Revision ID: 0060_workflow_import_sessions
Revises: 0059_secret_tags
Create Date: 2026-12-01 18:00:00

A new table only: `workflow_import_sessions`, the literal secrets a preview found in a file, sealed under the platform
key, until the person who read the file creates the drafts or the session expires. Downgrade drops the table.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0060_workflow_import_sessions"
down_revision: Union[str, Sequence[str], None] = "0059_secret_tags"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "workflow_import_sessions",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("key_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "id", name="workflow_import_sessions_pkey"),
    )
    op.create_index("ix_workflow_import_sessions_expires", "workflow_import_sessions", ["expires_at"])


def downgrade() -> None:
    op.drop_table("workflow_import_sessions")
