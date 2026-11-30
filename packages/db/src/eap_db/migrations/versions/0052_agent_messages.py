"""Messages between a supervising run and the agent runs it started in the background.

Revision ID: 0052_agent_messages
Revises: 0051_agent_supervision
Create Date: 2026-11-29 15:00:00

- `agent_links`: one row per background child: the run (and conversation) that started it, and the child's own
  conversation once a message reopened it. No foreign keys: a link whose run is gone is simply never matched again.
- `agent_messages`: one row per message, its state (queued, delivered, undeliverable) and the run that received it.
  The primary key (derived from the sender's tool call) and the claim of a queued row make delivery happen once.
- `ck_runs_parent_link` is relaxed: a child AGENT run may be a conversation turn (the first reopen of a finished child
  makes its run turn 1 of the child's conversation, so the follow-up turn has its history). Every row the previous
  release writes still satisfies it, so this is an expansion, not a contract step. NOT VALID: nothing to check.

See docs/agents/communication.md. Downgrade drops both tables: links and message history are deleted, runs and their
events stay. Child runs that became turns stay turns (the restored constraint is NOT VALID).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

_PARENT_LINK = (
    "(parent_run_id IS NULL AND parent_step_id IS NULL)"
    " OR (parent_run_id IS NOT NULL AND parent_step_id IS NOT NULL AND kind IN ('agent', 'workflow')"
    " AND (conversation_id IS NULL OR kind = 'agent'))"
)
_PARENT_LINK_BEFORE = (
    "(parent_run_id IS NULL AND parent_step_id IS NULL)"
    " OR (parent_run_id IS NOT NULL AND parent_step_id IS NOT NULL AND kind IN ('agent', 'workflow')"
    " AND conversation_id IS NULL)"
)

revision: str = "0052_agent_messages"
down_revision: Union[str, Sequence[str], None] = "0051_agent_supervision"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _timestamp(name: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable,
                     server_default=None if nullable else sa.text("now()"))


def _parent_link(check: str) -> None:
    # One statement, so no moment without the constraint.
    op.execute(
        "ALTER TABLE runs DROP CONSTRAINT ck_runs_parent_link,"
        f" ADD CONSTRAINT ck_runs_parent_link CHECK ({check}) NOT VALID"
    )


def upgrade() -> None:
    _parent_link(_PARENT_LINK)
    op.create_table(
        "agent_links",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("child_run_id", sa.String(), nullable=False),
        sa.Column("parent_run_id", sa.String(), nullable=False),
        sa.Column("parent_conversation_id", sa.String(), nullable=True),
        sa.Column("child_agent_id", sa.String(), nullable=True),
        sa.Column("child_conversation_id", sa.String(), nullable=True),
        _timestamp("created_at"),
        sa.PrimaryKeyConstraint("tenant_id", "child_run_id", name="agent_links_pkey"),
    )
    op.create_index("ix_agent_links_parent_run", "agent_links", ["tenant_id", "parent_run_id"])
    op.create_index(
        "ix_agent_links_parent_conversation", "agent_links", ["tenant_id", "parent_conversation_id"],
        postgresql_where=sa.text("parent_conversation_id IS NOT NULL"),
    )
    op.create_index(
        "ix_agent_links_child_conversation", "agent_links", ["tenant_id", "child_conversation_id"],
        postgresql_where=sa.text("child_conversation_id IS NOT NULL"),
    )
    op.create_table(
        "agent_messages",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("seq", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("child_run_id", sa.String(), nullable=False),
        sa.Column("direction", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("sender_run_id", sa.String(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("delivered_run_id", sa.String(), nullable=True),
        sa.Column("delivered_request", sa.Integer(), nullable=True),
        _timestamp("delivered_at", nullable=True),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.PrimaryKeyConstraint("tenant_id", "id", name="agent_messages_pkey"),
        sa.CheckConstraint("direction IN ('to_child', 'to_parent')", name="ck_agent_messages_direction"),
        sa.CheckConstraint("kind IN ('send', 'question', 'reply', 'notice')", name="ck_agent_messages_kind"),
        sa.CheckConstraint("state IN ('queued', 'delivered', 'undeliverable')", name="ck_agent_messages_state"),
    )
    op.create_index("ix_agent_messages_child", "agent_messages", ["tenant_id", "child_run_id", "seq"])
    op.create_index("ix_agent_messages_sender", "agent_messages", ["tenant_id", "sender_run_id"])
    op.create_index(
        "ix_agent_messages_delivered", "agent_messages", ["tenant_id", "delivered_run_id"],
        postgresql_where=sa.text("delivered_run_id IS NOT NULL"),
    )
    op.create_index(
        "ix_agent_messages_queued", "agent_messages", ["seq"], postgresql_where=sa.text("state = 'queued'"),
    )


def downgrade() -> None:
    op.drop_table("agent_messages")
    op.drop_table("agent_links")
    _parent_link(_PARENT_LINK_BEFORE)
