"""Messages added to a conversation without running the agent: `runs.appended`.

Revision ID: 0069_appended_messages
Revises: 0068_oauth_client_delete
Create Date: 2026-12-09 12:00:00

Expand only: one nullable column, NULL on every run. A turn with it set holds appended messages
(eap_run_store.appends). The previous release does not read the column, so while it still serves it shows such a turn
as an ordinary completed run. Downgrade drops the column: those turns stay, as completed runs without usage.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0069_appended_messages"
down_revision: Union[str, Sequence[str], None] = "0068_oauth_client_delete"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("appended", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "appended")
