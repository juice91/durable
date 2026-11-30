"""Retries of the worker's persistence steps on a transient database error (eap_run_store.is_transient).

`@DBOS.step(name=..., **DB_STEP_RETRY)` goes only on a step that a second execution cannot duplicate anything of:
a read, a keyed event write, a guarded status write, an insert of a deterministic id. A transient error does not say
whether the statement committed. Never on a step that calls a model, a tool or another service.

Eight attempts, the delays doubling from half a second: about a minute of waiting (plus what each attempt itself waits
for a connection), which covers a failover, a database restart and a pooler queue. DBOS records one result per step
however many attempts it took, so the retries change no run's step layout. A step that is still failing then raises
DBOSMaxStepRetriesExceeded; a run left unfinished by that is finished by eap_worker.stranded_runs.
"""

from __future__ import annotations

from typing import Any

from eap_run_store import is_transient

DB_STEP_RETRY: dict[str, Any] = {
    "retries_allowed": True,
    "max_attempts": 8,
    "interval_seconds": 0.5,
    "backoff_rate": 2.0,
    "should_retry": is_transient,
}

__all__ = ["DB_STEP_RETRY"]
