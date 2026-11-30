"""The API key that started a run.

Revision ID: 0050_run_started_by_key
Revises: 0049_run_subscriptions
Create Date: 2026-11-29 10:00:00

`runs.started_by_key` (text, NULL = no key): the id of the API key that started the run, directly or through a parent
run. Such a run acts with the key's rights, and only that key may decide its approvals (docs/iam.md, "API keys in the
policy path"). NULL for every earlier run; one started by a tenant key still names it in `runs.principal`. Downgrade
drops the column (the values are lost).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0050_run_started_by_key"
down_revision: Union[str, Sequence[str], None] = "0049_run_subscriptions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("started_by_key", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "started_by_key")
