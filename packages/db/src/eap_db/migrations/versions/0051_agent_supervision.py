"""Workflows an agent manages, and the assessments behind its approval cards.

Revision ID: 0051_agent_supervision
Revises: 0050_run_started_by_key
Create Date: 2026-11-29 12:00:00

`agent_workflows` records, per agent and workflow, whether the agent created the workflow, the hash of the draft it
last saved, and the first version it published with a person's approval (what `change_approval: first_publish`
depends on). `agent_action_assessments` records what a person was asked to approve for one tool call: the action, the
hashes of its arguments and of what it acts on, and why approval was needed. The API writes both and checks the second
before it publishes or activates. Downgrade drops both.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0051_agent_supervision"
down_revision: Union[str, Sequence[str], None] = "0050_run_started_by_key"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "agent_workflows",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("workflow_id", sa.String(), nullable=False),
        sa.Column("created", sa.Boolean(), nullable=False),
        sa.Column("draft_hash", sa.String(), nullable=True),
        sa.Column("approved_version", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "agent_id", "workflow_id", name="agent_workflows_pkey"),
    )
    op.create_table(
        "agent_action_assessments",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("tool_call_id", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("args_hash", sa.String(), nullable=False),
        sa.Column("subject_hash", sa.String(), nullable=False),
        sa.Column("needs_approval", sa.Boolean(), nullable=False),
        sa.Column("reasons", JSONB(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "run_id", "tool_call_id", name="agent_action_assessments_pkey"),
    )


def downgrade() -> None:
    op.drop_table("agent_action_assessments")
    op.drop_table("agent_workflows")
