"""Workflow imports (docs/workflows/import.md).

Revision ID: 0058_workflow_imports
Revises: 0057_connected_accounts
Create Date: 2026-12-01 12:00:00

A new table only: `workflow_imports`, one row per import: what was imported (format, content hash, file name, the
source address as given), who attested the right to use it, the drafts it created and the conversion report. The file
itself is not stored. Downgrade drops the table; the drafts stay.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0058_workflow_imports"
down_revision: Union[str, Sequence[str], None] = "0057_connected_accounts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "workflow_imports",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("format", sa.String(), nullable=False),
        sa.Column("sha256", sa.String(), nullable=False),
        sa.Column("file_name", sa.String(), nullable=False),
        sa.Column("source_url", sa.String(), nullable=True),
        sa.Column("attested_by", sa.String(), nullable=False),
        sa.Column("workflow_ids", JSONB(), nullable=False),
        sa.Column("agent_ids", JSONB(), nullable=False),
        sa.Column("report", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "id", name="workflow_imports_pkey"),
        sa.CheckConstraint("format IN ('n8n', 'dify')", name="ck_workflow_imports_format"),
    )
    op.create_index("ix_workflow_imports_tenant_created", "workflow_imports", ["tenant_id", "created_at"])


def downgrade() -> None:
    op.drop_table("workflow_imports")
