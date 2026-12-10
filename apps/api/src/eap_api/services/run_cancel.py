"""Cancel a run: the one durable path, for the cancel route and for a waiter that gives up.

Three steps, none of them holding a lock across another (loops D12):
1. the durable request: `cancel_requested` (key `cancel`, `{requested_by}`) in its own short transaction;
2. the DBOS cancel of the run's workflow tree, with no eap_app transaction open, because a worker's event
   append takes the run-row lock;
3. the guarded terminal write (`RunStore.cancel_run_tree`): `failed` with `run_cancelled`, or
   `needs_attention` for a run with a side effect still reserved (its outcome is unknown).
A knowledge-base source sync the run started is cancelled the same three steps after the run's own cascade. A
failure after step 1 leaves the durable request: the scheduled `eap.cancel_reconcile` (worker) re-runs steps 2
and 3, and a retried request does so at once.

Which runs: workflow, agent (a chat turn included), tool, eval and knowledge-base source sync runs. A child
agent, tool or eval run is cancelled only with its parent: its parent is waiting for it. Nobody waits for an agent
child started in the background (docs/agents/communication.md), so it can be cancelled on its own.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.orm import Session

from eap_api.ports import RunLauncher
from eap_api.services.access import Access
from eap_api.services.converse import require_converse, require_own_conversation
from eap_api.services.run_access import authorize_run
from eap_observability.redaction import log_failure
from eap_run_store import CANCEL_EVENT_KEY, AgentMessageStore, EventLog, RunStore
from eap_run_store.definition_errors import refuse

log = logging.getLogger("eap_api")

CANCEL_NOT_SUPPORTED = "cancel_not_supported"
CANCELLABLE_KINDS = ("workflow", "kb_source_sync", "agent", "tool", "eval")
ROOT_ONLY_KINDS = ("agent", "tool", "eval")
CANCEL_NOT_SUPPORTED_DETAIL = "this run cannot be cancelled"
CHILD_RUN_DETAIL = "a child run is cancelled with its parent run"
ALREADY_ENDED_DETAIL = "the run has already ended"
CANCEL_PENDING_DETAIL = "cancel recorded but not finished; it completes automatically, or retry the request"
ABANDONED_BY = "system:wait_timeout"


def _cascade(launcher: RunLauncher, run_id: uuid.UUID) -> None:
    """D12 step 2 (a seam the tests replace): cancel the run's DBOS workflow tree. The run's DBOS
    workflow id is its run id."""
    launcher.cancel_workflow_tree(workflow_id=str(run_id))


def _finish_cancel(run_store: Any, tenant_id: str, run_id: uuid.UUID) -> Any:
    """D12 step 3 (a seam the tests replace to inject a crash after the cascade)."""
    return run_store.cancel_run_tree(tenant_id, run_id)


def _cancel_child_syncs(
    run_store: Any, event_log: Any, launcher: RunLauncher, tenant_id: str, parent_id: uuid.UUID, requested_by: str
) -> None:
    """Cancel the sync runs a run started: each gets `cancel_requested` (a sync that already ended drops it),
    the DBOS cancel of its tree and the guarded terminal write. Idempotent; the caller maps a raise to 503."""
    for child in run_store.unfinished_child_syncs(tenant_id, parent_id):
        event_log.append(tenant_id, child, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": requested_by})
        _cascade(launcher, child)
        _finish_cancel(run_store, tenant_id, child)


class RunCancelService:
    def __init__(
        self, session: Session, run_store: RunStore, event_log: EventLog, launcher: RunLauncher,
        access: Access | None = None,
    ) -> None:
        self._db = session
        self._runs = run_store
        self._events = event_log
        self._launcher = launcher
        self._access = access  # None: no caller to check (see eap_api.services.access)

    def _authorize(self, tenant_id: str, run: dict[str, Any]) -> None:
        """Cancel is `run` on what the run belongs to (the model's run.can_cancel); a direct tool run is `run` on the
        tenant, as starting one is. A person who may only converse with the Architect stops the turns of the
        conversations they started."""
        access, kind = self._access, run.get("kind")
        if access is None or kind == "kb_source_sync":
            return
        if kind == "tool" and not run.get("parent_run_id"):
            access.require("run", "tenant", None)
            return
        if kind == "agent" and run.get("conversation_id") and run.get("agent_id"):
            if require_converse(access, self._db, tenant_id, run["agent_id"]):
                require_own_conversation(access, self._runs, tenant_id, run["conversation_id"])
            self._db.rollback()  # the check's reads: no transaction stays open across the cascade
            return
        authorize_run(access, self._runs, run, "run")

    def _finish(self, tenant_id: str, run_id: uuid.UUID, kind: str, requested_by: str) -> Any:
        """Steps 2 and 3, for the run and the source syncs it started."""
        _cascade(self._launcher, run_id)  # step 2: no eap_app lock or transaction is held here
        if kind != "kb_source_sync":
            _cancel_child_syncs(self._runs, self._events, self._launcher, tenant_id, run_id, requested_by)
        return _finish_cancel(self._runs, tenant_id, run_id)  # step 3

    def _find(self, tenant_id: str, run_id: uuid.UUID, *, may_cancel: bool) -> dict[str, Any]:
        """The run, when it exists, is of a kind that can be cancelled and is not a child cancelled with its parent.
        `may_cancel` checks the caller's right to cancel it; without, the right to read it (the card of a proposal)."""
        run = self._runs.get_run(tenant_id, run_id)
        if run is None:
            raise refuse(404, "Run not found")
        kind = run.get("kind")
        if kind not in CANCELLABLE_KINDS:
            raise refuse(409, CANCEL_NOT_SUPPORTED_DETAIL, code=CANCEL_NOT_SUPPORTED)
        if may_cancel:
            self._authorize(tenant_id, run)
        else:
            authorize_run(self._access, self._runs, run, "read")
        if kind in ROOT_ONLY_KINDS and run.get("parent_run_id") and not (
            AgentMessageStore(self._runs.engine).is_background_child(tenant_id, str(run_id))
        ):
            raise refuse(409, CHILD_RUN_DETAIL, code=CANCEL_NOT_SUPPORTED)
        return run

    def check(self, tenant_id: str, run_id: uuid.UUID) -> dict[str, Any]:
        """The run the caller may cancel, or the refusal `cancel` would answer (404, `cancel_not_supported`, 403).
        Nothing is changed."""
        return self._find(tenant_id, run_id, may_cancel=True)

    def inspect(self, tenant_id: str, run_id: uuid.UUID) -> dict[str, Any]:
        """The run as the card of a proposal to cancel it shows it: readable by the caller and cancellable at all."""
        return self._find(tenant_id, run_id, may_cancel=False)

    def lineage(self, tenant_id: str, run_id: uuid.UUID) -> list[str]:
        """The run and its parents, nearest first (runs nest two levels; the bound keeps a corrupt chain finite)."""
        chain: list[str] = []
        current: dict[str, Any] | None = self._runs.get_run(tenant_id, run_id)
        while current is not None and len(chain) < 4:
            chain.append(str(current["id"]))
            parent = current.get("parent_run_id")
            current = self._runs.get_run(tenant_id, uuid.UUID(str(parent))) if parent else None
        return chain

    def cancel(self, tenant_id: str, user_id: str, run_id: uuid.UUID) -> dict[str, Any]:
        """Cancel a run and its whole tree; the 202 body.

        The run ends `failed` (or `needs_attention` when a side effect was still reserved) with
        `run_cancelled`; idempotent, so a retry answers the same status (a run that ended by itself
        between the request and the terminal write keeps its own outcome, `cancelled` false)."""
        run = self.check(tenant_id, run_id)
        kind = run.get("kind")
        # Step 1, its own transaction (EventLog.append commits before returning): under the run-row
        # lock, an existing `cancel` is returned as it is, and after `end` a new key is dropped.
        requested = self._events.append(
            tenant_id, run_id, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": user_id}
        )
        if requested.dropped:
            raise refuse(409, ALREADY_ENDED_DETAIL)
        try:
            result = self._finish(tenant_id, run_id, kind, user_id)
        except Exception as exc:  # noqa: BLE001 - the durable request stands; the reconciler finishes it
            log_failure(
                log, "cancel not finished", exc, code="cancel_incomplete", level=logging.ERROR,
                run_id=str(run_id), tenant_id=tenant_id,
            )
            raise refuse(503, CANCEL_PENDING_DETAIL) from None
        end = self._events.get_event(tenant_id, run_id, "end")
        error_code = (end.data or {}).get("error_code") if end is not None else None
        current = self._runs.get_run(tenant_id, run_id) or run
        log.info("%s run %s cancel: tenant=%s status=%s", kind, run_id, tenant_id, result.status)
        return {
            "run_id": str(run_id),
            "kind": kind,
            "status": result.status or current["status"],
            "display_status": current["display_status"],
            "error_code": error_code,
            "cancelled": error_code == "run_cancelled",
            "requested_by": (requested.event.data or {}).get("requested_by"),
            "approvals_closed": result.approvals_closed,
        }

    def abandon(self, tenant_id: str, run_id: uuid.UUID) -> None:
        """Cancel a run nobody will read the answer of (a wait that timed out or was itself cancelled). Best
        effort and never raises: what is not finished here the reconciler finishes."""
        try:
            run = self._runs.get_run(tenant_id, run_id)
            if run is None:
                return
            requested = self._events.append(
                tenant_id, run_id, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": ABANDONED_BY}
            )
            if not requested.dropped:
                self._finish(tenant_id, run_id, run.get("kind") or "agent", ABANDONED_BY)
        except Exception as exc:  # noqa: BLE001 - the waiter's answer is the same either way
            log_failure(
                log, "wait for run: could not cancel the run", exc, code="cancel_incomplete",
                run_id=str(run_id), tenant_id=tenant_id,
            )
