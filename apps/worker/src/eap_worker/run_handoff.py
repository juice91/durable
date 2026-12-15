"""Hand a recorded run to DBOS from the worker, exactly as the API's launcher does (eap_api.launcher, the run hand-off
contract): enqueue by name through a `DBOSClient` against the system database, workflow id = run id, on the queue the
API uses. DBOS keeps one workflow per workflow id, so a repeated enqueue (a client's retry, a second sweep tick) attaches
to the existing workflow instead of starting another.

The worker cannot import `eap_api` (import-linter), so the names and queues are repeated here;
tests/ci/test_handoff_relaunch_parity.py runs every API `launch*` method and this module on the same run and fails when
the workflow name, queue, partition key, workflow id, version or arguments differ.
"""

from __future__ import annotations

from typing import Any

from eap_observability import dbos_trace_attributes
from eap_schemas.agent_run import AgentRunArgs
from eap_schemas.knowledge import kb_ingest_partition_key
from eap_schemas.run_queue import run_queue_target

from eap_worker.config import KB_INGEST_QUEUE_NAME

AGENT_RUN = "eap.agent_run"
TOOL_RUN = "eap.tool_run"
WORKFLOW_RUN = "eap.workflow_run"
EVAL_RUN = "eap.eval_run"
KB_INGEST = "eap.kb_ingest"


def enqueue_request(handoff: dict[str, Any], app_version: str) -> tuple[dict[str, Any], tuple[Any, ...]]:
    """`(options, args)` of `DBOSClient.enqueue(options, *args)` for a hand-off built by
    `eap_run_store.handoff_relaunch.HandoffStore.claim_relaunch`."""
    kind, run_id, tenant_id = handoff["kind"], handoff["run_id"], handoff["tenant_id"]
    target: dict[str, Any] = run_queue_target(tenant_id)
    if kind == "agent":
        name = AGENT_RUN
        args: tuple[Any, ...] = AgentRunArgs(
            run_id=run_id, tenant_id=tenant_id, agent_id=handoff["agent_id"], version=handoff["version"],
            spec_json=handoff["spec_json"], input_text=handoff["input"],
        ).positional()
    elif kind == "workflow":
        name, args = WORKFLOW_RUN, (run_id, tenant_id, handoff["workflow_version_id"], handoff["input"])
    elif kind == "tool":
        name, args = TOOL_RUN, (run_id, tenant_id, handoff["tool_id"], handoff["input"])
    elif kind == "eval":
        name, args = EVAL_RUN, (run_id, tenant_id, handoff["input"])
    elif kind == "kb_ingest":
        kb_id = handoff["knowledge_base_id"]
        name, args = KB_INGEST, (run_id, tenant_id, kb_id, handoff["input"])
        target = {"queue_name": KB_INGEST_QUEUE_NAME, "queue_partition_key": kb_ingest_partition_key(tenant_id, kb_id)}
    else:
        raise ValueError(f"no hand-off for run kind {kind!r}")
    options: dict[str, Any] = {**target, "workflow_name": name, "workflow_id": run_id, "app_version": app_version}
    attributes = dbos_trace_attributes(handoff.get("traceparent"))
    if attributes is not None:
        options["attributes"] = attributes
    return options, args


def hand_off(handoff: dict[str, Any]) -> None:
    """Enqueue the run's workflow. Raises when DBOS refuses (the caller records the attempt as failed)."""
    from eap_worker.kb_source_sync import _dbos_client
    from eap_worker.runtime import get_runtime

    options, args = enqueue_request(handoff, get_runtime().settings.app_version)
    _dbos_client().enqueue(options, *args)
