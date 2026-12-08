"""A deleted MCP OAuth client: `mcp_oauth_clients.deleted_at`.

Revision ID: 0068_oauth_client_delete
Revises: 0067_mcp_oauth
Create Date: 2026-12-08 12:00:00

Expand only: one nullable column. A client is deleted softly, because its connections (ended with it) keep naming it.
Deleting also disables the client, so the previous release, which does not read the column, refuses it too. Downgrade
drops the column: deleted clients come back disabled, with their connections still ended.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0068_oauth_client_delete"
down_revision: Union[str, Sequence[str], None] = "0067_mcp_oauth"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("mcp_oauth_clients", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("mcp_oauth_clients", "deleted_at")
