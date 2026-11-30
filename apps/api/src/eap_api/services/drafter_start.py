"""Starting drafter runs a few at a time.

`RunService.start_run` holds the agent's row lock on one pooled connection and writes the run on a second one. Every
draft of a tenant locks the same built-in drafter, so with more concurrent starts than the pool has connections the
waiters for the lock take the whole pool and the holder cannot get its second connection. Starts are short; they queue
here (without a thread) instead.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

import anyio
import anyio.to_thread
from anyio.lowlevel import RunVar

T = TypeVar("T")

CONCURRENT_STARTS = 4  # at most 8 of the pool's 15 connections

_limiter: RunVar[anyio.CapacityLimiter] = RunVar("eap_drafter_starts")


async def start_in_turn(start: Callable[[], T]) -> T:
    """Run the blocking `start` in a worker thread, at most CONCURRENT_STARTS at a time per event loop."""
    limiter = _limiter.get(None)
    if limiter is None:
        limiter = anyio.CapacityLimiter(CONCURRENT_STARTS)
        _limiter.set(limiter)
    return await anyio.to_thread.run_sync(start, limiter=limiter)
