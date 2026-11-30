"""Worker executor heartbeats, so a live worker can take over the runs of one that is gone.

Revision ID: 0045_worker_executors
Revises: 0044_member_admin_removals
Create Date: 2026-11-28 12:00:00

`worker_executors` has one row per (DBOS system schema, application version, executor id), written by
the worker's heartbeat. It is platform state, not tenant data. Downgrade drops it: runs of a removed
worker then wait again until a worker with its executor id returns.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0045_worker_executors"
down_revision: Union[str, Sequence[str], None] = "0044_member_admin_removals"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "worker_executors",
        sa.Column("system_schema", sa.String(), nullable=False),
        sa.Column("app_version", sa.String(), nullable=False),
        sa.Column("executor_id", sa.String(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("system_schema", "app_version", "executor_id", name="worker_executors_pkey"),
    )


def downgrade() -> None:
    op.drop_table("worker_executors")
