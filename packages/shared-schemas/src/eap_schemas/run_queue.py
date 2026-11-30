"""The DBOS queue of runs, shared by every process that enqueues one.

The queue is partitioned by tenant, so the worker can cap how many runs of one tenant it executes at
once (apps/worker run_queue.py). A DBOS queue is partitioned or not, so the partitioned one has a new
name; the worker still registers LEGACY_RUN_QUEUE_NAME (unpartitioned) so runs enqueued there before
the upgrade drain. DBOS accepts an enqueue on a partitioned queue without a partition key and then
never dequeues it: every enqueue takes its queue and key from `run_queue_target`, which refuses a
missing tenant.
"""

from __future__ import annotations

RUN_QUEUE_NAME = "eap-agent-runs-fair"
LEGACY_RUN_QUEUE_NAME = "eap-agent-runs"


def run_queue_partition_key(tenant_id: str) -> str:
    """The partition key of a tenant's runs; ValueError without a tenant (never a shared partition)."""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("a run cannot be enqueued without a tenant id (its queue partition key)")
    return tenant_id


def run_queue_target(tenant_id: str) -> dict[str, str]:
    """The `queue_name` and `queue_partition_key` enqueue options of a run of `tenant_id`."""
    return {"queue_name": RUN_QUEUE_NAME, "queue_partition_key": run_queue_partition_key(tenant_id)}
