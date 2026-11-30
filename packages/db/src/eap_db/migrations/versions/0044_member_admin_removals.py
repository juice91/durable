"""Admins the platform has just demoted or removed: the last-admin check does not count them while the identity
provider's member list may still show them.

Revision ID: 0044_member_admin_removals
Revises: 0043_external_access
Create Date: 2026-11-28 12:00:00

One row per (tenant, member), written before the change and expired by age (`eap_run_store.member_removals`). It holds
no member data beyond the identity provider's user id. Downgrade drops the table.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0044_member_admin_removals"
down_revision: Union[str, Sequence[str], None] = "0043_external_access"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "member_admin_removals",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("member_id", sa.String(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("tenant_id", "member_id", name="pk_member_admin_removals"),
    )


def downgrade() -> None:
    op.drop_table("member_admin_removals")
