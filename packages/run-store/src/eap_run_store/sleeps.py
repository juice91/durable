"""The `sleeping` display status of a workflow run, derived from its events (no projection, no migration).

A `sleep` step records `step_sleeping` {step_id, wake_at} under `...:sleeping` when it starts waiting, and ends
like every step with `...:completed` or `...:failed` under the same prefix."""

from __future__ import annotations

from typing import Any

from sqlalchemy import DateTime, String, cast, exists, func, select
from sqlalchemy.orm import aliased

from eap_run_store.store import ExecutionEventModel, RunModel

_SUFFIX = ":sleeping"

__all__ = ["open_sleep_wake_at"]


def open_sleep_wake_at(run_table: Any = RunModel) -> Any:
    """SQL (a scalar subquery correlated to `run_table`): the earliest wake-up time still ahead among the run's
    open sleeps, NULL when it has none or is not running. A wake-up that has passed does not count: the run is
    waking (or the step's end is about to be written)."""
    sleeping = aliased(ExecutionEventModel, name="sleep_event")
    ended = aliased(ExecutionEventModel, name="sleep_end_event")
    prefix = func.left(sleeping.event_key, func.length(sleeping.event_key) - len(_SUFFIX))
    wake_at = cast(sleeping.data["wake_at"].astext, DateTime(timezone=True))
    return (
        select(func.min(wake_at))
        .where(
            run_table.status == "running",
            sleeping.tenant_id == run_table.tenant_id,
            sleeping.run_id == run_table.id,
            sleeping.type == "step_sleeping",
            wake_at > func.now(),
            ~exists().where(
                ended.run_id == sleeping.run_id,
                ended.event_key.in_([func.concat(prefix, cast(":completed", String)),
                                     func.concat(prefix, cast(":failed", String))]),
            ),
        )
        .correlate(run_table)
        .scalar_subquery()
    )
