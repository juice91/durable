"""What a probe found a model takes as input (eap_run_store.model_probes).

Revision ID: 0061_model_capability_probes
Revises: 0060_workflow_import_sessions
Create Date: 2026-12-01 12:00:00

One new table, `model_capability_probes`: one row per model id (`provider:name`) and capability, shared by every
tenant. It holds the time and outcome of the latest probe, the last conclusive answer and a prober's claim. No
tenant data, no credential and nothing a provider answered. Downgrade drops it: every model is probed again.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0061_model_capability_probes"
down_revision: Union[str, Sequence[str], None] = "0060_workflow_import_sessions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _time(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def upgrade() -> None:
    op.create_table(
        "model_capability_probes",
        sa.Column("model_id", sa.String(), nullable=False),
        sa.Column("capability", sa.String(), nullable=False),
        _time("attempted_at"),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("supported", sa.Boolean(), nullable=True),
        _time("verdict_at"),
        _time("claimed_until"),
        sa.PrimaryKeyConstraint("model_id", "capability", name="model_capability_probes_pkey"),
        sa.CheckConstraint("outcome IN ('ok', 'wrong', 'refused', 'error')", name="ck_model_capability_probes_outcome"),
        sa.CheckConstraint("(supported IS NULL) = (verdict_at IS NULL)", name="ck_model_capability_probes_verdict"),
    )


def downgrade() -> None:
    op.drop_table("model_capability_probes")
