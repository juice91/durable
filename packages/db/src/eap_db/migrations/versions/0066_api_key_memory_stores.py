"""The memory store allowlist of a tenant API key (docs/memory/shared-memory.md, "External read access").

Revision ID: 0066_api_key_memory_stores
Revises: 0065_workflow_history_scrubs
Create Date: 2026-12-05 20:00:00

Expand only: one nullable column. NULL (every existing key) means what the other two allowlists mean: a key with none
reaches everything its scopes cover, a key with agent or workflow ids reaches no memory store. The previous release
neither writes nor reads the column; it serves no memory store to a key. Unlike the older allowlists the column has no
shape check: adding one to an existing table is a contract step, and the key store, its only writer, takes a list of
ids or NULL. Downgrade drops it: a key that was limited to memory stores keeps its empty agent and workflow lists, so it
reaches no agent or workflow.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0066_api_key_memory_stores"
down_revision: Union[str, Sequence[str], None] = "0065_workflow_history_scrubs"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("api_keys", sa.Column("memory_store_ids", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("api_keys", "memory_store_ids")
