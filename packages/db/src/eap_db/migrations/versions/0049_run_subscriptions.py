"""Run subscriptions: a run reaching a terminal status starts a turn of an agent in a conversation.

Revision ID: 0049_run_subscriptions
Revises: 0048_subscription_source_index
Create Date: 2026-11-28 20:00:00

- `run_subscriptions`: a tenant's subscriptions (conversation, source workflow or schedule, statuses, who created
  it). No foreign key to the conversation or the source: a subscription whose target is gone is disabled with a
  reason, it is not deleted with it.
- `run_subscription_deliveries`: one row per (subscription, source run): pending, started (the turn run) or skipped
  with a reason. The primary key is what makes a delivery happen once. It outlives a deleted subscription (the
  trace from a source run to the turn it started, and the loop chain).

The index on `runs` the worker scans with is 0048, built on its own so that it can be built concurrently.
Downgrade drops both tables: subscriptions and their delivery history are deleted, runs stay.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0049_run_subscriptions"
down_revision: Union[str, Sequence[str], None] = "0048_subscription_source_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_STATUSES = "'[\"completed\", \"failed\", \"skipped\", \"cancelled\"]'::jsonb"


def _timestamp(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable,
                     server_default=None if nullable else sa.text("now()"))


def upgrade() -> None:
    op.create_table(
        "run_subscriptions",
        sa.Column("id", postgresql.UUID(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.String(), nullable=False),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("workflow_id", sa.String(), nullable=False),
        sa.Column("schedule_id", postgresql.UUID(), nullable=True),
        sa.Column("on_statuses", postgresql.JSONB(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("disabled_reason", sa.String(), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("creator_kind", sa.String(), nullable=False),
        sa.Column("creator_subject", sa.Text(), nullable=False),
        sa.Column("creator_key_id", sa.String(), nullable=True),
        _timestamp("active_since"),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("id", name="run_subscriptions_pkey"),
        sa.CheckConstraint(
            f"jsonb_typeof(on_statuses) = 'array' AND on_statuses <> '[]'::jsonb AND on_statuses <@ {_STATUSES}",
            name="ck_run_subscriptions_on_statuses",
        ),
    )
    op.create_index("ix_run_subscriptions_tenant_created", "run_subscriptions", ["tenant_id", "created_at"])
    op.create_index(
        "uq_run_subscriptions_workflow", "run_subscriptions", ["tenant_id", "conversation_id", "workflow_id"],
        unique=True, postgresql_where=sa.text("schedule_id IS NULL"),
    )
    op.create_index(
        "uq_run_subscriptions_schedule", "run_subscriptions", ["tenant_id", "conversation_id", "schedule_id"],
        unique=True, postgresql_where=sa.text("schedule_id IS NOT NULL"),
    )
    op.create_table(
        "run_subscription_deliveries",
        sa.Column("subscription_id", postgresql.UUID(), nullable=False),
        sa.Column("source_run_id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("conversation_id", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("turn_run_id", sa.String(), nullable=False),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column("chain", postgresql.JSONB(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_finished_at", sa.DateTime(timezone=True), nullable=False),
        _timestamp("started_at", nullable=True),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("subscription_id", "source_run_id", name="run_subscription_deliveries_pkey"),
        sa.CheckConstraint("state IN ('pending', 'started', 'skipped')", name="ck_run_subscription_deliveries_state"),
    )
    op.create_index(
        "ix_run_subscription_deliveries_source", "run_subscription_deliveries", ["tenant_id", "source_run_id"]
    )
    op.create_index(
        "ix_run_subscription_deliveries_turn", "run_subscription_deliveries", ["tenant_id", "turn_run_id"]
    )
    op.create_index(
        "ix_run_subscription_deliveries_pending", "run_subscription_deliveries",
        ["subscription_id", "source_finished_at"], postgresql_where=sa.text("state = 'pending'"),
    )
    op.create_index(
        "ix_run_subscription_deliveries_started", "run_subscription_deliveries",
        ["subscription_id", "started_at"], postgresql_where=sa.text("state = 'started'"),
    )


def downgrade() -> None:
    op.drop_table("run_subscription_deliveries")
    op.drop_table("run_subscriptions")
