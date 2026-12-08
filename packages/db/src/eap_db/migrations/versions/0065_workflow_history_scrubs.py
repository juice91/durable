"""The pending scrubs of durable workflow history, recorded by forgetting memory (docs/configuration.md).

Scrub on forget is described there under "Workflow history".

Revision ID: 0065_workflow_history_scrubs
Revises: 0064_shared_memory
Create Date: 2026-12-05 18:00:00

Expand only: one new table and its index. The previous release neither writes nor reads it. It has no foreign key into
`runs` (a row is only an id and what to do with that run's history). Downgrade drops the table: pending scrubs are lost.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0065_workflow_history_scrubs"
down_revision: Union[str, Sequence[str], None] = "0064_shared_memory"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "workflow_history_scrubs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("last_error_code", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="workflow_history_scrubs_pkey"),
        sa.CheckConstraint("scope IN ('memory', 'all')", name="ck_workflow_history_scrubs_scope"),
    )
    op.create_index("ix_workflow_history_scrubs_due", "workflow_history_scrubs", ["next_attempt_at", "id"])


def downgrade() -> None:
    op.drop_table("workflow_history_scrubs")
