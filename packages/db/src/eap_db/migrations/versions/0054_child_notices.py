"""A background child's end reaches its parent: run subscriptions to a child run.

Revision ID: 0054_child_notices
Revises: 0053_agent_questions
Create Date: 2026-11-29 23:00:00

- `run_subscriptions` gains `source_run_id` (the child run whose thread is watched), with the agent or workflow it
  runs (`source_agent_id`, `source_workflow_id`, what the permission check reads). Such a row is created with the
  child and has no `workflow_id`, which becomes nullable.
- `agent_links.child_workflow_id`: a background workflow child is linked too (it has no agent).

Expands only: the previous release's subscriptions all have a workflow, and its delivery scan matches on it, so it
never sees the new rows' sources. Downgrade deletes the child subscriptions; their delivery history stays.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0054_child_notices"
down_revision: Union[str, Sequence[str], None] = "0053_agent_questions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("agent_links", sa.Column("child_workflow_id", sa.String(), nullable=True))
    op.add_column("run_subscriptions", sa.Column("source_run_id", sa.String(), nullable=True))
    op.add_column("run_subscriptions", sa.Column("source_agent_id", sa.String(), nullable=True))
    op.add_column("run_subscriptions", sa.Column("source_workflow_id", sa.String(), nullable=True))
    op.alter_column("run_subscriptions", "workflow_id", existing_type=sa.String(), nullable=True)
    op.create_index(
        "ix_run_subscriptions_source_run", "run_subscriptions", ["tenant_id", "source_run_id"],
        postgresql_where=sa.text("source_run_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("DELETE FROM run_subscriptions WHERE source_run_id IS NOT NULL")
    op.drop_index("ix_run_subscriptions_source_run", table_name="run_subscriptions")
    op.alter_column("run_subscriptions", "workflow_id", existing_type=sa.String(), nullable=False)
    op.drop_column("run_subscriptions", "source_workflow_id")
    op.drop_column("run_subscriptions", "source_agent_id")
    op.drop_column("run_subscriptions", "source_run_id")
    op.drop_column("agent_links", "child_workflow_id")
