"""The free-form AG-UI client context of an agent run.

Revision ID: 0047_run_client_context
Revises: 0046_shared_limits
Create Date: 2026-11-28 20:00:00

`runs.client_context` (JSONB, NULL = none): the unmapped `context` entries (`[{description, value}]`)
of an AG-UI turn of an agent with `accept_client_context`. The worker reads it in `eap.start_run` and
puts it in the turn's user prompt, so a recovered run builds the same prompt. It is caller data, like
`request_context`: deleting the conversation clears it, and it is never logged. NULL for every earlier
run. Downgrade drops the column (the values are lost).

Run the downgrade only with the worker queue drained: a turn still in flight with a client context
would be recovered by the old worker without it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0047_run_client_context"
down_revision: Union[str, Sequence[str], None] = "0046_shared_limits"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("client_context", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "client_context")
