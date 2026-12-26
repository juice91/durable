"""Secrets a run has used: `runs.secret_names`.

Revision ID: 0072_run_secret_names
Revises: 0071_eval_trials
Create Date: 2026-12-18 12:00:00

The names (never values) of the tenant secrets resolved into tool calls of a run tree, kept on its root run, so every
later tool result of the tree is masked, also after a worker restart (eap_worker.guarded_call). Compatible with the
previous release: a nullable column it does not name.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0072_run_secret_names"
down_revision: Union[str, Sequence[str], None] = "0071_eval_trials"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("secret_names", postgresql.ARRAY(sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "secret_names")
