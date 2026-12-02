"""The reads behind "why did my workflow fail" (docs/agents/supervision.md): a workflow's recent runs with the `end`
event each failure recorded, how many failed lately, and one run's step events. Every query is scoped by the tenant;
whether the caller may read the workflow is the service's question. An evaluation's case runs are never counted.

Blocking SQL: call it from a thread."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

FAILED_STATUSES = ("failed", "needs_attention")
STEP_EVENT_TYPES = ("step_started", "step_waiting", "step_sleeping", "step_completed", "step_failed")

# `ix_runs_tenant_workflow_created` serves the newest-first order.
_OF_WORKFLOW = (
    "FROM runs r LEFT JOIN execution_events e ON e.tenant_id = r.tenant_id AND e.run_id = r.id AND e.event_key = 'end' "
    "WHERE r.tenant_id = :t AND r.workflow_id = :wf AND r.kind = 'workflow' "
    "AND NOT EXISTS (SELECT 1 FROM runs p WHERE p.tenant_id = r.tenant_id AND p.id = r.parent_run_id AND p.kind = 'eval') "
)
_ROW = ("SELECT r.id, r.status, r.workflow_version, r.created_at, r.started_at, r.finished_at, r.error, "
        "e.data AS end_data ")
# A run somebody cancelled is neither a failure nor a success.
_NOT_CANCELLED = "AND COALESCE(e.data->>'error_code', '') <> 'run_cancelled' "
_PAGE = text(
    _ROW + _OF_WORKFLOW
    + "AND (CAST(:st AS text[]) IS NULL OR r.status = ANY(CAST(:st AS text[]))) "
    "AND (CAST(:since AS timestamptz) IS NULL OR r.created_at >= CAST(:since AS timestamptz)) "
    "ORDER BY r.created_at DESC, r.id DESC LIMIT :n"
)
_COUNTS = text(
    "SELECT count(*) FILTER (WHERE r.created_at >= :day) AS day, count(*) AS week " + _OF_WORKFLOW
    + "AND r.status IN ('failed', 'needs_attention') AND r.created_at >= :week " + _NOT_CANCELLED
)
_OUTCOMES = text(
    _ROW + _OF_WORKFLOW + "AND r.status IN ('completed', 'skipped', 'failed', 'needs_attention') " + _NOT_CANCELLED
    + "ORDER BY r.created_at DESC, r.id DESC LIMIT :n"
)
_END = text("SELECT data FROM execution_events WHERE tenant_id = :t AND run_id = :r AND event_key = 'end'")
_STEPS = text(
    "SELECT type, data, ts FROM execution_events WHERE tenant_id = :t AND run_id = :r AND type = ANY(:types) "
    "ORDER BY seq"
)
_SPEC = text("SELECT spec FROM workflow_versions WHERE tenant_id = :t AND workflow_id = :wf AND version = :v")


def workflow_runs_page(
    conn: Connection, tenant_id: str, workflow_id: str, *, statuses: Sequence[str] | None, since: datetime | None,
    limit: int,
) -> list[dict[str, Any]]:
    """The newest `limit` runs of the workflow (any version), newest first."""
    rows = conn.execute(_PAGE, {
        "t": tenant_id, "wf": workflow_id, "st": None if statuses is None else list(statuses), "since": since, "n": limit,
    })
    return [dict(row) for row in rows.mappings()]


def failure_counts(conn: Connection, tenant_id: str, workflow_id: str, now: datetime) -> tuple[int, int]:
    """Failed runs created in the last 24 hours and in the last 7 days."""
    row = conn.execute(_COUNTS, {
        "t": tenant_id, "wf": workflow_id, "day": now - timedelta(hours=24), "week": now - timedelta(days=7),
    }).one()
    return int(row.day), int(row.week)


def latest_outcomes(conn: Connection, tenant_id: str, workflow_id: str, limit: int) -> list[dict[str, Any]]:
    """The newest ended runs, newest first, without the cancelled ones."""
    rows = conn.execute(_OUTCOMES, {"t": tenant_id, "wf": workflow_id, "n": limit})
    return [dict(row) for row in rows.mappings()]


def run_end(conn: Connection, tenant_id: str, run_id: str) -> dict[str, Any] | None:
    """The data of the run's `end` event, or None."""
    row = conn.execute(_END, {"t": tenant_id, "r": run_id}).first()
    return None if row is None else dict(row.data)


def step_events(conn: Connection, tenant_id: str, run_id: str) -> list[dict[str, Any]]:
    """The run's step events in order: `{type, data, ts}`."""
    rows = conn.execute(_STEPS, {"t": tenant_id, "r": run_id, "types": list(STEP_EVENT_TYPES)})
    return [dict(row) for row in rows.mappings()]


def version_spec(conn: Connection, tenant_id: str, workflow_id: str, version: int) -> dict[str, Any] | None:
    row = conn.execute(_SPEC, {"t": tenant_id, "wf": workflow_id, "v": version}).first()
    return None if row is None else dict(row.spec)


__all__ = [
    "FAILED_STATUSES", "STEP_EVENT_TYPES", "failure_counts", "latest_outcomes", "run_end", "step_events",
    "version_spec", "workflow_runs_page",
]
