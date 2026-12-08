"""Removing text from the DBOS system database. Every statement on it is here.

DBOS has a public call to delete a workflow (history retention uses it) and none to scrub one, so scrub on forget
writes DBOS's tables itself. `USED_COLUMNS` names every column this touches and `TABLES_WITHOUT_RUN_TEXT` the other
tables; worker_tests/test_history_scrub.py holds both to the installed DBOS, so an upgrade that renames a column or adds
a table fails there instead of leaving text behind.

A scrubbed workflow keeps its rows: a repeated hand-off of its id still attaches to it, and DBOS still reads it. Its
payloads become `PLACEHOLDER` (an error becomes a `RuntimeError` saying so), in DBOS's default serialization; its
events, streams and messages are deleted. Only a finished workflow is touched, under a lock on its status row."""

from __future__ import annotations

import base64
import pickle
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from sqlalchemy import case, column, delete, or_, select, table, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.sql.expression import ColumnElement, TableClause

from eap_run_store.history_scrubs import ALL, MEMORY

from eap_worker.history_steps import carries_memory
from eap_worker.runtime import get_runtime

PLACEHOLDER = "eap:history-scrubbed"
SCRUBBED = "scrubbed"
ACTIVE = "active"
_SERIALIZATION = "py_pickle"  # what `_stored` writes
# DBOS statuses that record nothing further (recovery never picks the last one up by itself).
SETTLED = ("SUCCESS", "ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED")

USED_COLUMNS: Mapping[str, set[str]] = {
    "workflow_status": {"workflow_uuid", "status", "inputs", "output", "error", "serialization"},
    "workflow_input": {"workflow_uuid", "inputs"},
    "workflow_output": {"workflow_uuid", "output", "error"},
    "operation_outputs": {"workflow_uuid", "function_name", "output", "error", "serialization"},
    "workflow_events": {"workflow_uuid", "value"},
    "workflow_events_history": {"workflow_uuid", "value"},
    "streams": {"workflow_uuid", "value"},
    "notifications": {"destination_uuid", "message"},
}
# Schedules (their context is the platform's own settings), queues, versions, stored object keys, migrations.
TABLES_WITHOUT_RUN_TEXT = frozenset(
    {"application_versions", "dbos_migrations", "event_dispatch_kv", "external_objects", "queues", "workflow_schedules"}
)
_DELETED = (("workflow_events", "workflow_uuid"), ("workflow_events_history", "workflow_uuid"),
            ("streams", "workflow_uuid"), ("notifications", "destination_uuid"))


def _stored(value: Any) -> str:
    """`value` as DBOS's default serializer (`py_pickle`) stores it."""
    return base64.b64encode(pickle.dumps(value)).decode("ascii")


class WorkflowPayloads:
    def __init__(self, engine: Engine, schema: str) -> None:
        self.engine = engine
        self._table: dict[str, TableClause] = {
            name: table(name, *(column(c) for c in sorted(columns)), schema=schema)
            for name, columns in USED_COLUMNS.items()
        }

    def derived(self, run_ids: Collection[str]) -> dict[str, list[str]]:
        """The workflow ids of each run: its own (the run id), the ones named after it (`{run}:memory-observe`, ...)
        and its scorings (`score:{run}:...`). One query for all of them."""
        found: dict[str, list[str]] = {run_id: [run_id] for run_id in run_ids}
        if not found:
            return found
        key = self._table["workflow_status"].c.workflow_uuid
        patterns = [pattern for run_id in found for pattern in (f"{run_id}:%", f"score:{run_id}:%")]
        with self.engine.connect() as conn:
            for workflow_id in conn.execute(select(key).where(or_(*(key.like(p) for p in patterns)))).scalars():
                parts = workflow_id.split(":")
                owner = parts[1] if parts[0] == "score" else parts[0]
                if owner in found:
                    found[owner].append(workflow_id)
        return found

    def scrub(self, run_id: str, scope: str, workflow_ids: Sequence[str] | None = None) -> str:
        """Scrub the history of one run (`memory`: the results that can hold memory; `all`: every payload) in one
        transaction. `ACTIVE`, with nothing changed, while any of its workflows is unfinished. Idempotent."""
        if scope not in (MEMORY, ALL):
            raise ValueError(f"unknown scrub scope {scope!r}")
        wanted = list(workflow_ids or self.derived([run_id])[run_id])
        status = self._table["workflow_status"]
        locked = (
            select(status.c.workflow_uuid, status.c.status)
            .where(status.c.workflow_uuid.in_(wanted))
            .order_by(status.c.workflow_uuid)
            .with_for_update()
        )
        with self.engine.begin() as conn:
            rows = conn.execute(locked).all()
            if any(row.status not in SETTLED for row in rows):
                return ACTIVE
            ids = [row.workflow_uuid for row in rows]
            if not ids:
                return SCRUBBED  # nothing kept (never started, or deleted by history retention)
            self._scrub_steps(conn, ids, memory_only=scope == MEMORY)
            if scope == ALL:
                self._scrub_workflows(conn, ids)
        return SCRUBBED

    def _scrub_steps(self, conn: Connection, ids: list[str], *, memory_only: bool) -> None:
        steps = self._table["operation_outputs"]
        mine = steps.c.workflow_uuid.in_(ids)
        names = conn.execute(select(steps.c.function_name).where(mine).distinct()).scalars().all()
        if memory_only:
            names = [name for name in names if carries_memory(name)]
        conn.execute(
            update(steps)
            .where(mine, steps.c.function_name.in_(names),
                   or_(steps.c.output.is_not(None), steps.c.error.is_not(None)))
            .values(**_replaced(steps, _placeholders()), serialization=_SERIALIZATION)
        )

    def _scrub_workflows(self, conn: Connection, ids: list[str]) -> None:
        payloads = _placeholders()
        inputs = _stored({"args": (), "kwargs": {}})
        # The status row's serialization also reads the input and output tables.
        status = self._table["workflow_status"]
        conn.execute(
            update(status)
            .where(status.c.workflow_uuid.in_(ids))
            .values(**_replaced(status, {**payloads, "inputs": inputs}), serialization=_SERIALIZATION)
        )
        stored = self._table["workflow_input"]
        conn.execute(
            update(stored).where(stored.c.workflow_uuid.in_(ids), stored.c.inputs.is_not(None)).values(inputs=inputs)
        )
        results = self._table["workflow_output"]
        conn.execute(update(results).where(results.c.workflow_uuid.in_(ids)).values(**_replaced(results, payloads)))
        for name, key in _DELETED:
            conn.execute(delete(self._table[name]).where(self._table[name].c[key].in_(ids)))


def _placeholders() -> dict[str, str]:
    return {"output": _stored(PLACEHOLDER), "error": _stored(RuntimeError(PLACEHOLDER))}


def _replaced(target: TableClause, values: Mapping[str, str]) -> dict[str, ColumnElement[Any]]:
    """Each column's new value where it holds one; an empty column stays empty."""
    return {name: case((target.c[name].is_not(None), value)) for name, value in values.items()}


def from_runtime() -> WorkflowPayloads:
    """On this worker's DBOS system database."""
    from eap_worker.schedule_tick import _dbos_engine_for

    settings = get_runtime().settings
    return WorkflowPayloads(_dbos_engine_for(settings.dbos_system_database_url), settings.dbos_system_schema)


__all__ = [
    "ACTIVE", "PLACEHOLDER", "SCRUBBED", "SETTLED", "TABLES_WITHOUT_RUN_TEXT", "USED_COLUMNS", "WorkflowPayloads",
    "from_runtime",
]
