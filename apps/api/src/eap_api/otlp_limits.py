"""A per-caller token bucket for the OTLP trace endpoint (one bucket per API key, or per tenant for
the dev bearer): a guard against a runaway exporter, not billing. The bucket here is this process's; with
`EAP_RATE_LIMIT_BACKEND=shared` a request it admits then takes a token of the bucket every API process
shares (`eap_api.shared_limits`), so the limit is the deployment's, not each process's.

`EAP_OTLP_RATE_LIMIT_PER_MINUTE` (default 600 requests, also the burst); 0 turns the limit off.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from typing import Protocol

DEFAULT_RATE_PER_MINUTE = 600
MAX_BUCKETS = 10_000


def rate_limit_from_env() -> int:
    raw = os.environ.get("EAP_OTLP_RATE_LIMIT_PER_MINUTE", "").strip()
    try:
        return max(int(raw), 0) if raw else DEFAULT_RATE_PER_MINUTE
    except ValueError:
        return DEFAULT_RATE_PER_MINUTE


class SharedBuckets(Protocol):
    def acquire(self, key: str, per_minute: int) -> float | None: ...


class TokenBucketLimiter:
    def __init__(
        self, per_minute: int, clock: Callable[[], float] = time.monotonic, shared: SharedBuckets | None = None
    ) -> None:
        self.capacity = per_minute
        self._shared = shared
        self.rate = per_minute / 60.0
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, last)

    def acquire(self, key: str) -> float | None:
        """None when the request may go ahead, else the seconds until a token is available. Blocks on the database
        with `shared`: call it off the event loop."""
        if self.capacity <= 0:
            return None
        wait = self._acquire_local(key)
        if wait is None and self._shared is not None:
            return self._shared.acquire(key, self.capacity)
        return wait

    def _acquire_local(self, key: str) -> float | None:
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.capacity), now))
            tokens = min(float(self.capacity), tokens + (now - last) * self.rate)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                if len(self._buckets) > MAX_BUCKETS:
                    self._evict(now)
                return None
            self._buckets[key] = (tokens, now)
            return (1.0 - tokens) / self.rate

    def _evict(self, now: float) -> None:
        full_after = self.capacity / self.rate
        for key in [k for k, (_, last) in self._buckets.items() if now - last > full_after]:
            del self._buckets[key]
