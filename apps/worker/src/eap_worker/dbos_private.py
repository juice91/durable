"""Every private DBOS symbol the worker uses, in one place.

DBOS exposes none of these publicly. `worker_tests/test_dbos_private.py` checks each entry of
`PRIVATE_SYMBOLS` against the installed DBOS, and `dbos` in pyproject.toml is capped below the next
minor version, so an upgrade that moves one fails that test and names the code to change.
"""

from __future__ import annotations

from typing import Any

from dbos import DBOS
from dbos._core import ActiveWorkflowById
from dbos._error import (
    DBOSAwaitedWorkflowCancelledError,
    DBOSWorkflowCancelledError,
    DBOSWorkflowConflictIDError,
)

__all__ = [
    "PRIVATE_SYMBOLS",
    "ActiveWorkflowById",
    "DBOSAwaitedWorkflowCancelledError",
    "DBOSWorkflowCancelledError",
    "DBOSWorkflowConflictIDError",
    "get_active_workflows",
    "recover_pending_workflows",
    "set_active_workflows",
]

# (dotted name, what the worker does with it, where)
PRIVATE_SYMBOLS: tuple[tuple[str, str, str], ...] = (
    ("dbos._core.ActiveWorkflowById", "base class of the parkable registry (add/_remove/_lock/_m/count_for_*)",
     "eap_worker.run_queue"),
    ("dbos._dbos.DBOS._active_workflows_set", "instance attribute replaced so queue counts skip parked runs",
     "eap_worker.run_queue.install"),
    ("dbos._dbos.DBOS._recover_pending_workflows", "re-enqueues a dead executor's pending runs (no public call)",
     "eap_worker.executor_takeover.dbos_recover"),
    ("dbos._error.DBOSAwaitedWorkflowCancelledError", "an awaited child was cancelled; ends only that wait",
     "eap_worker.agent_tools, workflow_tools, workflow_run"),
    ("dbos._error.DBOSWorkflowCancelledError", "this workflow is being cancelled; must propagate",
     "eap_worker.workflow_run"),
    ("dbos._error.DBOSWorkflowConflictIDError", "a workflow id is already taken by another input",
     "eap_worker.workflow_run"),
    ("dbos._serialization.DBOSDefaultSerializer", "pickle round-trip of step errors (test only)",
     "worker_tests/test_tool_run_errors.py"),
    ("dbos._context.OTEL_CARRIER_ATTRIBUTE", "name of the attribute carrying the trace context (mirrored as a string)",
     "eap_observability.DBOS_OTEL_CARRIER_ATTRIBUTE"),
)


def get_active_workflows(dbos: Any) -> Any:
    return getattr(dbos, "_active_workflows_set", None)


def set_active_workflows(dbos: Any, registry: ActiveWorkflowById) -> None:
    dbos._active_workflows_set = registry


def recover_pending_workflows(executor_ids: list[str]) -> None:
    DBOS._recover_pending_workflows(executor_ids)
