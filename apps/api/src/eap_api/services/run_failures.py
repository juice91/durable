"""Why runs failed, as people and Bots read it (docs/agents/supervision.md, "Why a run failed").

Built from what the run recorded (`runs.error`, its step and `end` events, the published spec) and classified by
`eap_schemas.failures`. It returns no step input or output and no tool's own words. It checks no permission: the caller
has already decided that the run, or its workflow, may be read."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from eap_observability.redaction import redact
from eap_run_store import ENQUEUE_FAILED_ERROR, run_failures
from eap_schemas.failures import classify_failure, short_error
from eap_schemas.http_request import HTTP_TOOL_IDS

MAX_TIMELINE_STEPS = 100
# The streak of consecutive failures is read from at most this many runs.
MAX_STREAK = 50
_LOOP_TYPES = frozenset({"loop", "foreach"})
# A reference to a step's output in a stored step: a `$ref` or a template placeholder.
_STEP_REF = re.compile(r"steps\.([A-Za-z0-9_-]+)")
_STEP_STATUS = {
    "step_started": "running", "step_waiting": "waiting", "step_sleeping": "waiting", "step_completed": "completed",
    "step_failed": "failed",
}


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _steps_of(spec: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Every step of a stored spec by id, loop bodies included."""
    found: dict[str, dict[str, Any]] = {}
    pending = list((spec or {}).get("steps") or [])
    while pending:
        step = pending.pop()
        found[str(step.get("id"))] = step
        body = step.get("body")
        if isinstance(body, dict):
            pending.extend(body.get("steps") or [])
    return found


def _shown(error: str | None, code: str | None) -> str | None:
    text = short_error(error, code)
    return None if text is None else redact(text, max_length=320)


class _Run:
    """One failed run's recorded facts, read once."""

    def __init__(self, reader: RunFailureReader, tenant_id: str, row: dict[str, Any]) -> None:
        self.reader, self.tenant, self.row = reader, tenant_id, row
        self.steps = reader.steps(tenant_id, row.get("workflow_id"), row.get("workflow_version"))
        self._events: list[dict[str, Any]] | None = None

    @property
    def events(self) -> list[dict[str, Any]]:
        if self._events is None:
            self._events = self.reader.events(self.tenant, str(self.row["id"]))
        return self._events

    def upstream_refused(self, step_id: str | None) -> bool:
        """Whether the step reads the output of an `http.request` step whose target answered with an error status."""
        step = self.steps.get(step_id or "")
        if step is None:
            return False
        asked = {
            ref for ref in set(_STEP_REF.findall(json.dumps(step))) - {step_id}
            if self.steps.get(ref, {}).get("tool_id") in HTTP_TOOL_IDS
        }
        if not asked:
            return False
        latest: dict[str, Any] = {}
        for event in self.events:
            if event["type"] == "step_completed" and event["data"].get("step_id") in asked:
                latest[event["data"]["step_id"]] = event["data"].get("output")
        return any(isinstance(o, dict) and o.get("ok") is False and isinstance(o.get("status"), int)
                   for o in latest.values())

    def step_failure(self, step_id: str | None, code: str | None, error: str | None, data: dict[str, Any]) -> dict[str, Any]:
        step = self.steps.get(step_id or "", {})
        return {
            "step_id": step_id, "step_type": step.get("type"), "tool_id": step.get("tool_id"), "error_code": code,
            "classification": classify_failure(code, error, data=data, upstream_refused=self.upstream_refused(step_id)),
            "error": _shown(error, code),
        }

    def failure(self, end: dict[str, Any] | None) -> dict[str, Any]:
        data = end or {}
        code = data.get("error_code")
        error = data.get("error") or self.row.get("error")
        if code is None and error == ENQUEUE_FAILED_ERROR:
            code = "run_not_started"
        step_id = data.get("step_id")
        # A failed loop ends on the loop step: the body step that failed it says more.
        if self.steps.get(step_id or "", {}).get("type") in _LOOP_TYPES:
            inner = [e["data"] for e in self.events
                     if e["type"] == "step_failed" and e["data"].get("scope") and e["data"].get("error_code") == code]
            if inner:
                step_id, data = inner[-1].get("step_id"), inner[-1]
        return self.step_failure(step_id, code, error, data)


class RunFailureReader:
    def __init__(self, session: Session) -> None:
        self._db = session
        self._specs: dict[tuple[str, str, int], dict[str, dict[str, Any]]] = {}

    # -- reads -----------------------------------------------------------------------------------

    def steps(self, tenant_id: str, workflow_id: str | None, version: int | None) -> dict[str, dict[str, Any]]:
        if workflow_id is None or version is None:
            return {}
        key = (tenant_id, str(workflow_id), version)
        if key not in self._specs:
            spec = run_failures.version_spec(self._db.connection(), tenant_id, str(workflow_id), version)
            self._specs[key] = _steps_of(spec)
        return self._specs[key]

    def events(self, tenant_id: str, run_id: str) -> list[dict[str, Any]]:
        return run_failures.step_events(self._db.connection(), tenant_id, run_id)

    # -- views -----------------------------------------------------------------------------------

    def failure_of(self, tenant_id: str, run: dict[str, Any]) -> dict[str, Any] | None:
        """The `failure` of a run row, or None for a run that did not fail."""
        if run.get("status") not in run_failures.FAILED_STATUSES:
            return None
        end = run_failures.run_end(self._db.connection(), tenant_id, str(run["id"]))
        return _Run(self, tenant_id, run).failure(end)

    def _run_view(self, tenant_id: str, workflow_id: str, row: dict[str, Any]) -> dict[str, Any]:
        view = {
            "run_id": str(row["id"]), "status": row["status"], "workflow_version": row["workflow_version"],
            "created_at": _iso(row["created_at"]), "started_at": _iso(row["started_at"]),
            "ended_at": _iso(row["finished_at"]),
        }
        if row["status"] in run_failures.FAILED_STATUSES:
            run = _Run(self, tenant_id, {**row, "workflow_id": workflow_id})
            view["failure"] = run.failure(row["end_data"])
        return view

    def summary(self, tenant_id: str, workflow_id: str, now: datetime | None = None) -> dict[str, Any]:
        """How often the workflow failed lately, and whether the failures since its last success are of one kind."""
        conn = self._db.connection()
        day, week = run_failures.failure_counts(conn, tenant_id, workflow_id, now or datetime.now(timezone.utc))
        streak: list[str] = []
        for row in run_failures.latest_outcomes(conn, tenant_id, workflow_id, MAX_STREAK):
            if row["status"] not in run_failures.FAILED_STATUSES:
                break
            streak.append(self._run_view(tenant_id, workflow_id, row)["failure"]["classification"])
        return {
            "failures_24h": day, "failures_7d": week, "consecutive_failures": len(streak),
            "latest_failures_share_classification": len(set(streak)) == 1,
            "latest_classification": streak[0] if streak else None,
        }

    def current(self, tenant_id: str, workflow_id: str) -> dict[str, Any] | None:
        """The newest ended run's failure with its `run_id`, or None when that run did not fail."""
        for row in run_failures.latest_outcomes(self._db.connection(), tenant_id, workflow_id, 1):
            if row["status"] in run_failures.FAILED_STATUSES:
                return {"run_id": str(row["id"]), **self._run_view(tenant_id, workflow_id, row)["failure"]}
        return None

    def runs(
        self, tenant_id: str, workflow_id: str, *, statuses: list[str] | None, since: datetime | None, limit: int
    ) -> dict[str, Any]:
        rows = run_failures.workflow_runs_page(
            self._db.connection(), tenant_id, workflow_id, statuses=statuses, since=since, limit=limit + 1)
        return {
            "workflow_id": workflow_id, "runs": [self._run_view(tenant_id, workflow_id, r) for r in rows[:limit]],
            "more": len(rows) > limit, "summary": self.summary(tenant_id, workflow_id),
        }

    def timeline(self, tenant_id: str, run: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        """One entry per step execution (a loop body step once per iteration), in the order they started: the last
        `MAX_TIMELINE_STEPS`, and whether earlier ones were left out."""
        read = _Run(self, tenant_id, run)
        entries: dict[tuple[str, str], dict[str, Any]] = {}
        for event in read.events:
            data = event["data"]
            step_id, scope = str(data.get("step_id")), data.get("scope")
            key = (step_id, json.dumps(scope or [], sort_keys=True))
            entry = entries.get(key)
            if entry is None:
                step = read.steps.get(step_id, {})
                entry = entries[key] = {
                    "step_id": step_id, "step_type": step.get("type") or data.get("step_type"),
                    "tool_id": step.get("tool_id"), **({"scope": scope} if scope else {}), "status": "running",
                    "started_at": _iso(event["ts"]), "ended_at": None,
                }
            entry["status"] = _STEP_STATUS[event["type"]]
            if event["type"] in ("step_completed", "step_failed"):
                entry["ended_at"] = _iso(event["ts"])
            if event["type"] == "step_failed":
                found = read.step_failure(step_id, data.get("error_code"), data.get("error"), data)
                entry.update({k: found[k] for k in ("error_code", "classification", "error")})
        steps = list(entries.values())
        return steps[-MAX_TIMELINE_STEPS:], len(steps) > MAX_TIMELINE_STEPS


__all__ = ["MAX_STREAK", "MAX_TIMELINE_STEPS", "RunFailureReader"]
