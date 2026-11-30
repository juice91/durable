"""Questions a child run asks its parent (docs/agents/communication.md, "ask and reply").

Revision ID: 0053_agent_questions
Revises: 0052_agent_messages
Create Date: 2026-11-29 20:00:00

Three nullable columns of `agent_messages`: who a question waits for (`route`: parent, then person), the parent's reply
deadline, and the question a reply answers. A reply's id is derived from its question, so the primary key allows one
answer. Downgrade drops the columns; the messages stay.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0053_agent_questions"
down_revision: Union[str, Sequence[str], None] = "0052_agent_messages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("agent_messages", sa.Column("route", sa.String(), nullable=True))
    op.add_column("agent_messages", sa.Column("deadline", sa.DateTime(timezone=True), nullable=True))
    op.add_column("agent_messages", sa.Column("reply_to", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_messages", "reply_to")
    op.drop_column("agent_messages", "deadline")
    op.drop_column("agent_messages", "route")
