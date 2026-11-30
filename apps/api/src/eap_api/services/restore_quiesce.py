"""Whether a restore is quiesced: while it is, the API takes no change."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from eap_run_store import RestoreQuiesceStore


class RestoreGate:
    """The answer, read from the database at most once per `TTL_SECONDS`, so it costs one query now and then and a
    release opens the API without a restart. A failed read raises: a change is never let through unchecked."""

    TTL_SECONDS = 2.0

    def __init__(self, store: RestoreQuiesceStore, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._store = store
        self._clock = clock
        self._lock = threading.Lock()
        self._read_at: float | None = None
        self._quiesced = False

    def quiesced(self) -> bool:
        with self._lock:
            now = self._clock()
            if self._read_at is None or now - self._read_at >= self.TTL_SECONDS:
                self._quiesced = self._store.active() is not None
                self._read_at = now
            return self._quiesced
