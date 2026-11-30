"""One member write per tenant at a time, across every API replica.

A membership source's last-admin check is read-then-write in the identity provider, so the platform serialises the
writes: `MembersService` holds the tenant's Postgres advisory lock (`eap_run_store.member_lock`) around each one.
Fail closed: no lock, no write (503). The hold is bounded, and the bound is shorter than the idle timeout of the
transaction that owns the lock, so the lock outlives the write it covers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Protocol

from eap_observability.redaction import log_failure

from eap_api.services.errors import Unavailable

log = logging.getLogger(__name__)

WAIT_SECONDS = 30.0  # how long a write waits for another one of the same tenant
HOLD_SECONDS = 60.0  # how long a write may take; below eap_run_store.member_lock.DEFAULT_IDLE_TIMEOUT_SECONDS
POLL_SECONDS = 0.1


class Held(Protocol):
    def release(self) -> None: ...


class LockStore(Protocol):
    def try_acquire(self, tenant_id: str) -> Held | None: ...


class MemberWriteGate:
    def __init__(
        self, locks: LockStore, *, wait_seconds: float = WAIT_SECONDS, hold_seconds: float = HOLD_SECONDS,
        poll_seconds: float = POLL_SECONDS, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._locks = locks
        self._wait = wait_seconds
        self._hold = hold_seconds
        self._poll = poll_seconds
        self._sleep = sleep

    @asynccontextmanager
    async def hold(self, tenant_id: str) -> AsyncIterator[None]:
        held = await self._acquire(tenant_id)
        try:
            deadline = asyncio.timeout(self._hold)
            try:
                async with deadline:
                    yield
            except TimeoutError:
                if not deadline.expired():
                    raise
                raise Unavailable(
                    "the identity provider took too long; reload the members list before trying again",
                    code="members_write_timeout",
                ) from None
        finally:
            await asyncio.shield(asyncio.to_thread(held.release))

    async def _acquire(self, tenant_id: str) -> Held:
        loop = asyncio.get_running_loop()
        until = loop.time() + self._wait
        while True:
            attempt = asyncio.ensure_future(asyncio.to_thread(self._locks.try_acquire, tenant_id))
            try:
                held = await asyncio.shield(attempt)
            except asyncio.CancelledError:
                attempt.add_done_callback(_release_late)  # the thread goes on: give back what it gets
                raise
            except Exception as exc:
                log_failure(log, "the member write lock could not be taken", exc, code="members_lock_unavailable")
                raise Unavailable(
                    "members cannot be changed right now: the write lock is not available",
                    code="members_lock_unavailable",
                ) from None
            if held is not None:
                return held
            if loop.time() >= until:
                raise Unavailable(
                    "another member change is still running; try again in a moment", code="members_busy"
                )
            await self._sleep(self._poll)


def _release_late(attempt: asyncio.Future) -> None:
    if attempt.cancelled() or attempt.exception() is not None:
        return
    held = attempt.result()
    if held is not None:
        attempt.get_loop().run_in_executor(None, held.release)
