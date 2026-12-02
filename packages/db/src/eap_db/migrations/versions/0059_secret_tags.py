"""Tags on tenant secrets (docs/secrets.md).

Revision ID: 0059_secret_tags
Revises: 0058_workflow_imports
Create Date: 2026-12-01 18:00:00

`tenant_secrets.tags`: the labels a tenant puts on a secret, beside its other metadata (never derived from the value).
A column with a server default only, so the previous release keeps inserting and reading. Downgrade drops it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "0059_secret_tags"
down_revision: Union[str, Sequence[str], None] = "0058_workflow_imports"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tenant_secrets",
        sa.Column("tags", ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'::text[]")),
    )


def downgrade() -> None:
    op.drop_column("tenant_secrets", "tags")
