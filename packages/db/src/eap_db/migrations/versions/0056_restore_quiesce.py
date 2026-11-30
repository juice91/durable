"""The state of a quiesced restore (docs/configuration.md and deploy/README.md, "Quiesced restore").

Revision ID: 0056_restore_quiesce
Revises: 0055_kb_images
Create Date: 2026-11-30 12:00:00

`restore_quiesce` holds one row per restore of the databases. While a row has no `released_at`, the platform is
quiesced: the worker refuses to start and the API refuses changes. `report` records what the quiesce cancelled,
flagged and paused, which is also what the release puts back. Platform-wide: no tenant column.

Created only when absent: `pg_restore --clean` of a dump older than this migration leaves the table of the replaced
database in place, and the upgrade that follows the restore must still run. Downgrade drops it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0056_restore_quiesce"
down_revision: Union[str, Sequence[str], None] = "0055_kb_images"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # This schema only: a table of the same name further down the search path is not this one.
    present = op.get_bind().execute(sa.text(
        "SELECT 1 FROM pg_tables WHERE schemaname = current_schema() AND tablename = 'restore_quiesce'"
    )).first()
    if present is not None:
        return
    op.create_table(
        "restore_quiesce",
        sa.Column("id", sa.Integer(), sa.Identity(), nullable=False),
        sa.Column("entered_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("report", JSONB(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="restore_quiesce_pkey"),
    )


def downgrade() -> None:
    op.drop_table("restore_quiesce")
