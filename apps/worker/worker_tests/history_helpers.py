"""Reading and ageing the real DBOS tables of a test's private system schema."""

from __future__ import annotations

import base64
import pickle
import time
from typing import Any

from sqlalchemy import create_engine, text

from worker_tests.conftest import DBOS_DB_URL

# (table, workflow id column, payload columns)
PAYLOADS = (
    ("workflow_status", "workflow_uuid", ("inputs", "output", "error")),
    ("workflow_input", "workflow_uuid", ("inputs",)),
    ("workflow_output", "workflow_uuid", ("output", "error")),
    ("operation_outputs", "workflow_uuid", ("output", "error")),
    ("workflow_events", "workflow_uuid", ("value",)),
    ("workflow_events_history", "workflow_uuid", ("value",)),
    ("streams", "workflow_uuid", ("value",)),
    ("notifications", "destination_uuid", ("message",)),
)


def dbos_engine():
    return create_engine(DBOS_DB_URL.replace("postgresql://", "postgresql+psycopg://", 1))


def readable(value: str) -> str:
    """A stored payload as text: DBOS stores base64 pickles (or JSON)."""
    try:
        return repr(pickle.loads(base64.b64decode(value, validate=True)))  # noqa: S301 - the test's own data
    except Exception:  # noqa: BLE001 - not a pickle: JSON or plain text
        return value


def history(schema: str, run_id: str) -> list[tuple[str, str, str]]:
    """(table, step name or "", payload as text) of the run's workflow and every workflow derived from it."""
    found: list[tuple[str, str, str]] = []
    engine = dbos_engine()
    try:
        with engine.connect() as conn:
            for table, key, columns in PAYLOADS:
                step = "function_name" if table == "operation_outputs" else "''"
                rows = conn.execute(
                    text(
                        f"SELECT {step} AS step, {', '.join(columns)} FROM {schema}.{table}"
                        f" WHERE {key} = :r OR {key} LIKE :derived OR {key} LIKE :score"
                    ),
                    {"r": run_id, "derived": f"{run_id}:%", "score": f"score:{run_id}:%"},
                ).mappings()
                for row in rows:
                    found += [(table, row["step"], readable(row[c])) for c in columns if row[c] is not None]
    finally:
        engine.dispose()
    return found


def holding(schema: str, run_id: str, needle: str) -> set[tuple[str, str]]:
    """Where `needle` appears in the run's history: (table, step name)."""
    return {(table, step) for table, step, payload in history(schema, run_id) if needle in payload}


def sql(statement: str, **params: Any) -> None:
    engine = dbos_engine()
    try:
        with engine.begin() as conn:
            conn.execute(text(statement), params)
    finally:
        engine.dispose()


def age(schema: str, workflow_id: str, days: float) -> None:
    """Make the workflow look `days` old."""
    at = int((time.time() - days * 86400) * 1000)
    sql(
        f"UPDATE {schema}.workflow_status SET created_at = :at, updated_at = :at, completed_at = :at"
        " WHERE workflow_uuid = :w",
        at=at, w=workflow_id,
    )


def set_status(schema: str, workflow_id: str, status: str) -> None:
    # A queue nobody listens on: a faked unfinished workflow is never picked up.
    sql(
        f"UPDATE {schema}.workflow_status SET status = :s, queue_name = 'history-test-nobody' WHERE workflow_uuid = :w",
        s=status, w=workflow_id,
    )
