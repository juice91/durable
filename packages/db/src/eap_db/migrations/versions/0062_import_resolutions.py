"""The Architect's resolutions of an import's open items (docs/workflows/import.md).

Revision ID: 0062_import_resolutions
Revises: 0061_model_capability_probes
Create Date: 2026-12-02 12:00:00

Expand only: two new tables. `workflow_import_drafts`: for each workflow an import created, its draft as the import
wrote it (kept for comparison, without any e-mail address a person chose as a default) and the cleaned parameters of
the nodes that stayed open; the import's own record still holds no text of the file. Earlier imports have no row.
`workflow_import_resolutions`: one row per time the Architect was asked about one workflow, with the draft before it,
the items asked and the per-item results. At most one row of a workflow is running. Downgrade drops both; the drafts
stay.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0062_import_resolutions"
down_revision: Union[str, Sequence[str], None] = "0061_model_capability_probes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "workflow_import_drafts",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("workflow_id", sa.String(), nullable=False),
        sa.Column("import_id", sa.String(), nullable=False),
        sa.Column("original_spec", JSONB(), nullable=False),
        sa.Column("open_parameters", JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "workflow_id", name="workflow_import_drafts_pkey"),
    )
    op.create_table(
        "workflow_import_resolutions",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("import_id", sa.String(), nullable=False),
        sa.Column("workflow_id", sa.String(), nullable=False),
        sa.Column("workflow_slug", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("requested_by", sa.String(), nullable=False),
        sa.Column("complete", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("items", JSONB(), nullable=False),
        sa.Column("baseline_spec", JSONB(), nullable=False),
        sa.Column("baseline_revision", sa.Integer(), nullable=False),
        sa.Column("saved_spec", JSONB(), nullable=True),
        sa.Column("result", JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("tenant_id", "id", name="workflow_import_resolutions_pkey"),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'failed')", name="ck_workflow_import_resolutions_status"),
    )
    op.create_index(
        "ix_workflow_import_resolutions_workflow", "workflow_import_resolutions",
        ["tenant_id", "workflow_id", "created_at"])
    op.create_index(
        "uq_workflow_import_resolutions_run", "workflow_import_resolutions", ["tenant_id", "run_id"], unique=True)
    op.create_index(
        "uq_workflow_import_resolutions_running", "workflow_import_resolutions", ["tenant_id", "workflow_id"],
        unique=True, postgresql_where=sa.text("status = 'running'"))


def downgrade() -> None:
    op.drop_table("workflow_import_resolutions")
    op.drop_table("workflow_import_drafts")
