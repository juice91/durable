"""The index a run subscription's worker scans `runs` with, built without blocking writes to `runs`.

Revision ID: 0048_subscription_source_index
Revises: 0047_run_client_context
Create Date: 2026-11-28 20:00:00

`ix_runs_subscription_source`: finished workflow runs of one workflow, by finish time.

Built `CONCURRENTLY` in an autocommit block, so runs go on being written while it is built (the migration connects to
Postgres itself, never through a transaction pooler). Safe to run again: a build that was interrupted leaves an
invalid index, which is dropped and built again; a finished one is kept. It waits at most
EAP_MIGRATE_INDEX_LOCK_TIMEOUT (60s) for the transactions it must outlive, then fails with `LockNotAvailable`, which
the deploy retries. It is a revision of its own, before the subscription tables, so that a failed build leaves the
database at the revision before it and the previous release can be put back.

Leaving the transaction commits what ran before in it, and the deploy relies on a failed upgrade leaving no trace
(deploy/README.md, "Failed deploys"). So the index is built concurrently only when this revision is the first of the
upgrade to write: the ordinary deploy. With earlier revisions pending (a new database, several releases at once), or
in a transaction the caller opened (tests, programmatic upgrades), it is an ordinary build inside the transaction,
which blocks writes to `runs` while it runs. Downgrade drops the index under the same rule.
"""
import os
import re
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0048_subscription_source_index"
down_revision: Union[str, Sequence[str], None] = "0047_run_client_context"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX = "ix_runs_subscription_source"
LOCK_TIMEOUT_ENV = "EAP_MIGRATE_INDEX_LOCK_TIMEOUT"
_CREATE = "ON runs (tenant_id, workflow_id, finished_at) WHERE kind = 'workflow' AND finished_at IS NOT NULL"
_INVALID = sa.text(
    "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
    " WHERE c.relname = :name AND c.relnamespace = current_schema()::regnamespace AND NOT i.indisvalid"
)


def _concurrently() -> bool:
    """Whether the transaction may be left for a concurrent statement: Alembic owns it and it has written nothing yet
    (nothing would be committed early)."""
    context = op.get_context()
    if context.as_sql or getattr(context, "_in_external_transaction", True):
        return False
    return op.get_bind().execute(sa.text("SELECT pg_current_xact_id_if_assigned() IS NULL")).scalar_one()


def _lock_timeout() -> str:
    value = os.environ.get(LOCK_TIMEOUT_ENV, "").strip() or "60s"
    if not re.fullmatch(r"\d{1,7}(ms|s|min)?", value):
        raise RuntimeError(f"{LOCK_TIMEOUT_ENV} must be a duration such as 60s, not {value!r}")
    return value


def _drop_if_invalid(how: str) -> None:
    if not op.get_context().as_sql and op.get_bind().execute(_INVALID, {"name": INDEX}).scalar_one():
        op.execute(f"DROP INDEX {how} IF EXISTS {INDEX}")


def upgrade() -> None:
    if not _concurrently():
        op.execute("SET LOCAL lock_timeout = '5s'")
        _drop_if_invalid("")
        op.execute(f"CREATE INDEX IF NOT EXISTS {INDEX} {_CREATE}")
        return
    timeout = _lock_timeout()
    with op.get_context().autocommit_block():
        op.execute(f"SET lock_timeout = '{timeout}'")
        try:
            _drop_if_invalid("CONCURRENTLY")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} {_CREATE}")
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    if not _concurrently():
        op.execute(f"DROP INDEX IF EXISTS {INDEX}")
        return
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
