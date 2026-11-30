"""The cross-process lock of member writes (no table of its own).

A membership source checks "is this the last admin?" and then writes, in the identity provider. The API holds this
per-tenant Postgres advisory lock around that, so two replicas cannot both pass the check. The lock belongs to a
transaction that stays open for the write: closing the connection, or losing it, releases it, and a pooled connection
can never come back still holding it. An attempt never waits (the caller polls), so a waiter keeps no connection."""

from __future__ import annotations

import logging
import threading

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

log = logging.getLogger(__name__)

DEFAULT_IDLE_TIMEOUT_SECONDS = 120  # above the longest a write may hold the lock (eap_api.services.member_lock)
DEFAULT_MAX_HOLDERS = 4  # connections this process may keep for held locks, so they cannot take the whole pool

# `SET LOCAL` takes no bind parameters; set_config(..., true) is the same thing and does.
_IDLE_TIMEOUT = text("SELECT set_config('idle_in_transaction_session_timeout', :ms, true)")
_TRY_LOCK = text("SELECT pg_try_advisory_xact_lock(hashtextextended('eap.members:' || :t, 0))")


class HeldMemberLock:
    def __init__(self, connection: Connection, slots: threading.BoundedSemaphore) -> None:
        self.connection = connection
        self._slots = slots

    def release(self) -> None:
        """Release the lock. Never raises: a dead connection has already lost the lock, and the write is over."""
        try:
            try:
                self.connection.rollback()  # ends the transaction, which releases the lock
            except Exception as exc:
                log.warning("the member write lock's connection failed on release (%s)", type(exc).__name__)
                self.connection.invalidate()  # never back into the pool
            finally:
                self.connection.close()
        finally:
            self._slots.release()


class MemberWriteLock:
    def __init__(
        self, engine: Engine, *, idle_timeout_seconds: int = DEFAULT_IDLE_TIMEOUT_SECONDS,
        max_holders: int = DEFAULT_MAX_HOLDERS,
    ) -> None:
        self.engine = engine
        self._idle_timeout_ms = str(idle_timeout_seconds * 1000)
        self._slots = threading.BoundedSemaphore(max_holders)

    def try_acquire(self, tenant_id: str) -> HeldMemberLock | None:
        """The tenant's lock, or None when another holder has it (or this process holds too many). Raises when the
        database cannot answer."""
        if not self._slots.acquire(blocking=False):
            return None
        connection: Connection | None = None
        held: HeldMemberLock | None = None
        try:
            connection = self.engine.connect()
            connection.execute(_IDLE_TIMEOUT, {"ms": self._idle_timeout_ms})
            if connection.execute(_TRY_LOCK, {"t": tenant_id}).scalar():
                held = HeldMemberLock(connection, self._slots)
            return held
        finally:
            if held is None:
                try:
                    if connection is not None:
                        connection.close()
                finally:
                    self._slots.release()
