"""The cross-process lock of the scheduled IAM link reconcile (no table of its own).

Every worker may start the reconcile (the hourly tick, and each one when it starts), so it runs under this Postgres
advisory lock: whoever does not get it leaves the work to the holder. The lock belongs to a transaction that stays open
meanwhile (it works behind a pooler in transaction mode): closing or losing the connection releases it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import Engine

_SETTINGS = text("SELECT set_config('idle_in_transaction_session_timeout', '0', true)")
_TRY_LOCK = text("SELECT pg_try_advisory_xact_lock(hashtextextended('eap.iam_link_reconcile', 0))")


@contextmanager
def link_reconcile_lock(engine: Engine) -> Iterator[bool]:
    """Yields True while this process holds the lock, False (at once, no waiting) when another one does."""
    with engine.connect() as connection:
        connection.execute(_SETTINGS)
        yield bool(connection.execute(_TRY_LOCK).scalar_one())
        # Leaving the connection block rolls the transaction back, which releases the lock.
