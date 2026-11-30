"""The cross-process lock of the startup reconcile of seeded agents (no table of its own).

Every API process reconciles the built-in agents when it starts, and they start together. The reconcile runs under this
Postgres advisory lock, so one process does the work and the others, once it is their turn, find nothing left to do. The
lock belongs to a transaction that stays open meanwhile: closing or losing the connection releases it, and a pooled
connection can never come back still holding it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import Engine

DEFAULT_WAIT_SECONDS = 120

# `SET LOCAL` takes no bind parameters; set_config(..., true) is the same thing and does.
_SETTINGS = text(
    "SELECT set_config('lock_timeout', :wait, true), set_config('idle_in_transaction_session_timeout', '0', true)"
)
_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended('eap.seed_reconcile', 0))")


@contextmanager
def seed_reconcile_lock(engine: Engine, *, wait_seconds: int = DEFAULT_WAIT_SECONDS) -> Iterator[None]:
    """Hold the lock for the block, waiting at most `wait_seconds` for another holder (then the database's lock
    timeout error is raised)."""
    with engine.connect() as connection:
        connection.execute(_SETTINGS, {"wait": f"{wait_seconds}s"})
        connection.execute(_LOCK)
        yield
        # Leaving the connection block rolls the transaction back, which releases the lock.
