"""Proposals of operation cards: `operation_proposals`.

Revision ID: 0070_operation_proposals
Revises: 0069_appended_messages
Create Date: 2026-12-09 15:00:00

Expand only: one new table and its indexes. The previous release neither writes nor reads it. A row is what a Bot
proposed (operation and arguments), the card the platform wrote for it with its hash, and the claim and the minimal
result of the change an approver made. It has no foreign key (a run may belong to another branch) and changes no
existing table. Downgrade drops the table: open proposals are lost (their runs then read the call as not found).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0070_operation_proposals"
down_revision: Union[str, Sequence[str], None] = "0069_appended_messages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STATUS_CHECK = "status IN ('open', 'claimed', 'succeeded', 'failed', 'unknown', 'stale', 'denied', 'refused')"


def upgrade() -> None:
    op.create_table(
        "operation_proposals",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("tool_call_id", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.String(), nullable=True),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("acts_for", sa.String(), nullable=False),
        sa.Column("operation", sa.String(), nullable=False),
        sa.Column("args", postgresql.JSONB(), nullable=False),
        sa.Column("args_hash", sa.String(), nullable=False),
        sa.Column("subject_hash", sa.String(), nullable=True),
        sa.Column("card", postgresql.JSONB(), nullable=True),
        sa.Column("card_hash", sa.String(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("tier", sa.SmallInteger(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("code", sa.String(), nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("ids", postgresql.JSONB(), nullable=True),
        sa.Column("approver", sa.String(), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("tenant_id", "id", name="operation_proposals_pkey"),
        sa.UniqueConstraint("tenant_id", "run_id", "tool_call_id", name="uq_operation_proposals_call"),
        sa.CheckConstraint(STATUS_CHECK, name="ck_operation_proposals_status"),
        sa.CheckConstraint("tier IN (1, 2, 3)", name="ck_operation_proposals_tier"),
    )
    op.create_index("ix_operation_proposals_conversation", "operation_proposals", ["tenant_id", "conversation_id", "status"])
    op.create_index("ix_operation_proposals_run", "operation_proposals", ["tenant_id", "run_id"])


def downgrade() -> None:
    op.drop_table("operation_proposals")
