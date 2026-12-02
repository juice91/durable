"""The run row as the outbox: finding the recorded runs whose hand-off to the orchestrator was lost, and claiming one
relaunch of such a run (`eap_worker.stranded_runs` is the one caller; it does the enqueue).

An API request records a run (one commit) and then enqueues its DBOS workflow, workflow id = run id. A crash between
the two leaves a `queued` run with no workflow. A client retry with the same run id heals it; when none comes, the
sweep launches the run as recorded, exactly as that retry would: the same arguments, built from the stored row only,
on the same queue. DBOS keeps one workflow per workflow id, so a sweep that overlaps another sweep tick or a client
retry cannot start a second one.

What is relaunched (`RELAUNCH_KINDS`): the runs an API request creates and hands off itself: `agent` (conversation
turns and draft test runs included), `workflow`, `tool`, `eval` and `kb_ingest`. Never relaunched here: a child run (its
parent starts it), a scheduled run, and the runs another sweep starts (external clients, run subscriptions, agent
messages: excluded by the caller), a `kb_source_sync` run (its sync row is written after the run row, so the request's
retry is what starts it) and anything whose cancel was requested.

Every claim is audited (`run.handoff_relaunch`, by `system:stranded-runs`, detail `count` = the attempt number), and
that audit row is also the attempt counter: after `max_attempts` claims, or while the last one is younger than the
grace, nothing more is claimed, and the stranded sweep's close-as-failed of an absent run is the last resort.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from eap_run_store.audit import AuditEntry, add_in_session
from eap_run_store.store import CANCEL_EVENT_KEY, STRANDED_ACTOR, lock_run_for_append

RELAUNCH_AUDIT_ACTION = "run.handoff_relaunch"
RELAUNCH_REASON = "handoff_lost"
RELAUNCH_KINDS = ("agent", "workflow", "tool", "eval", "kb_ingest")
# The version number the hand-off carries for a draft test run (the run's own snapshot is the spec): eap_api's
# DRAFT_HANDOFF_VERSION; tests/ci/test_handoff_relaunch_parity.py keeps the two equal.
DRAFT_HANDOFF_VERSION = 0

_COLUMNS = """
    r.id AS run_id, r.tenant_id, r.kind, r.created_at, r.agent_id, r.agent_version, r.draft_spec, av.spec AS agent_spec,
    r.tool_id, wv.id AS workflow_version_id, r.knowledge_base_id, r.input, r.traceparent
"""
_FROM = """
    FROM runs r
    LEFT JOIN agent_versions av ON av.tenant_id = r.tenant_id AND av.agent_id = r.agent_id
         AND av.version = r.agent_version
    LEFT JOIN workflow_versions wv ON wv.tenant_id = r.tenant_id AND wv.workflow_id = r.workflow_id
         AND wv.version = r.workflow_version
"""
# A run the sweep may hand over: still queued, started by an API request (no parent, no schedule), not cancelled, and
# with everything its hand-off needs on the row. `quiet` is how long since it last changed.
_WHERE = """
    WHERE r.status = 'queued' AND r.parent_run_id IS NULL AND r.schedule_id IS NULL
      AND r.kind = ANY(:kinds) AND r.input IS NOT NULL
      AND greatest(r.updated_at, coalesce(r.heartbeat_at, r.updated_at)) < now() - make_interval(secs => :grace)
      AND greatest(r.updated_at, coalesce(r.heartbeat_at, r.updated_at)) >= now() - make_interval(secs => :until)
      AND NOT EXISTS (SELECT 1 FROM execution_events e WHERE e.tenant_id = r.tenant_id AND e.run_id = r.id
                      AND e.event_key = :cancel)
      AND (   (r.kind = 'agent' AND (r.draft_spec IS NOT NULL OR av.spec IS NOT NULL))
           OR (r.kind = 'workflow' AND wv.id IS NOT NULL)
           OR (r.kind = 'tool' AND r.tool_id IS NOT NULL)
           OR (r.kind = 'eval')
           OR (r.kind = 'kb_ingest' AND r.knowledge_base_id IS NOT NULL))
"""
_ATTEMPTS = (
    "(SELECT count(*) FROM audit_log a WHERE a.tenant_id = r.tenant_id AND a.resource_kind = 'run'"
    " AND a.resource_id = r.id AND a.action = :action)"
)


class HandoffStore:
    """Reads across tenants (the worker's sweep); every write is of one run, scoped by its tenant."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.Session = sessionmaker(bind=engine)

    @staticmethod
    def _params(grace: timedelta, until: timedelta) -> dict[str, Any]:
        return {
            "kinds": list(RELAUNCH_KINDS), "cancel": CANCEL_EVENT_KEY, "action": RELAUNCH_AUDIT_ACTION,
            "grace": grace.total_seconds(), "until": until.total_seconds(),
        }

    def find_unhanded(
        self, grace: timedelta, until: timedelta, max_attempts: int, limit: int,
        after: tuple[Any, str] | None = None,
    ) -> list[dict[str, str]]:
        """Candidates, oldest first (`[{tenant_id, run_id, created_at}]`): recorded runs still `queued` that have been
        quiet for `grace` but not yet for `until` (the stranded sweep closes the older ones), with attempts left.
        `after` = (created_at, run_id) of the previous page's last row. Whether DBOS already has a workflow for a
        candidate is the caller's question (a queue backlog is not a lost hand-off)."""
        paging = " AND (r.created_at, r.id) > (:after_at, :after_id)" if after is not None else ""
        query = (
            f"SELECT r.id AS run_id, r.tenant_id, r.created_at {_FROM} {_WHERE} AND {_ATTEMPTS} < :max_attempts{paging}"
            " ORDER BY r.created_at, r.id LIMIT :n"
        )
        params = {
            **self._params(grace, until), "max_attempts": max_attempts, "n": limit,
            **({} if after is None else {"after_at": after[0], "after_id": after[1]}),
        }
        with self.engine.connect() as conn:
            rows = conn.execute(text(query), params).mappings().all()
        return [{"tenant_id": r["tenant_id"], "run_id": str(r["run_id"]), "created_at": r["created_at"]} for r in rows]

    def claim_relaunch(
        self, tenant_id: str, run_id: str, *, grace: timedelta, until: timedelta, max_attempts: int
    ) -> dict[str, Any] | None:
        """Claim one relaunch of the run, in one transaction under its row lock: the attempt's audit row is written
        and what the hand-off needs is returned (`{kind, attempt, run_id, tenant_id, traceparent, ...}`).

        None, nothing written, when the run is no longer a candidate (it started, finished, was cancelled, or is
        younger than `grace`), when `max_attempts` claims were made already, or when the last claim is younger than
        `grace` (the hand-off of that attempt may still be arriving, or a concurrent sweep made it)."""
        with self.Session() as session:
            if lock_run_for_append(session, tenant_id, run_id) is None:
                session.rollback()
                return None
            row = session.execute(
                text(f"SELECT {_COLUMNS} {_FROM} {_WHERE} AND r.id = :run_id AND r.tenant_id = :tenant_id"),
                {**self._params(grace, until), "run_id": run_id, "tenant_id": tenant_id},
            ).mappings().one_or_none()
            if row is None:
                session.rollback()
                return None
            made = session.execute(
                text(
                    "SELECT count(*) AS n, coalesce(bool_or(a.at >= now() - make_interval(secs => :grace)), false)"
                    " AS recent FROM audit_log a WHERE a.tenant_id = :tenant_id AND a.resource_kind = 'run'"
                    " AND a.resource_id = :run_id AND a.action = :action"
                ),
                {"grace": grace.total_seconds(), "tenant_id": tenant_id, "run_id": run_id,
                 "action": RELAUNCH_AUDIT_ACTION},
            ).one()
            if made.n >= max_attempts or made.recent:
                session.rollback()
                return None
            attempt = made.n + 1
            add_in_session(
                session,
                AuditEntry(
                    tenant_id=tenant_id, actor_kind="system", actor_subject=STRANDED_ACTOR,
                    action=RELAUNCH_AUDIT_ACTION, outcome="success", resource_kind="run", resource_id=run_id,
                    run_id=run_id, detail={"reason": RELAUNCH_REASON, "count": attempt},
                ),
            )
            session.commit()
        return _handoff(row, attempt)


def _handoff(row: Any, attempt: int) -> dict[str, Any]:
    """The hand-off of a recorded run, built from the row alone: the arguments of the API launcher's `launch*`."""
    handoff: dict[str, Any] = {
        "kind": row["kind"], "attempt": attempt, "run_id": str(row["run_id"]), "tenant_id": row["tenant_id"],
        "traceparent": row["traceparent"], "input": row["input"],
    }
    if row["kind"] == "agent":
        draft = row["draft_spec"] is not None
        handoff.update(
            agent_id=str(row["agent_id"]),
            version=DRAFT_HANDOFF_VERSION if draft else row["agent_version"],
            spec_json=json.dumps(row["draft_spec"] if draft else row["agent_spec"]),
        )
    elif row["kind"] == "workflow":
        handoff["workflow_version_id"] = str(row["workflow_version_id"])
    elif row["kind"] == "tool":
        handoff["tool_id"] = row["tool_id"]
    elif row["kind"] == "kb_ingest":
        handoff["knowledge_base_id"] = str(row["knowledge_base_id"])
    return handoff


__all__ = [
    "DRAFT_HANDOFF_VERSION",
    "RELAUNCH_AUDIT_ACTION",
    "RELAUNCH_KINDS",
    "RELAUNCH_REASON",
    "HandoffStore",
]
