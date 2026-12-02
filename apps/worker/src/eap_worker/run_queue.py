"""The run queue on the worker: its registration and caps, enqueuing from inside the worker, and the
slots of runs that are waiting.

Caps, both per worker process (eap_schemas.run_queue names the queue):

- EAP_RUN_QUEUE_WORKER_CONCURRENCY (32): runs one worker executes at once, so a burst is spread over
  the workers and the rest stays queued.
- EAP_RUN_QUEUE_TENANT_CONCURRENCY (16, never above the worker cap): of those, runs of one tenant (the
  queue is partitioned by tenant; each poll visits the partitions with queued runs in random order).

What counts is a run the worker took from the queue. Child runs (sub-workflows, workflows and agents
as tools, eval cases, parallel branches, loop iterations) are started in the process that runs their
parent and take no slot of their own: a parent that waits for a queued child could otherwise hold the
slot its child needs.

A run waiting for a person, for a `sleep` step or for another queued run may wait for days, so it gives
its slot back for the wait (`parked`), as do the runs above it that await it (`link_child`). It counts
again when it goes on, so a worker can briefly exceed a cap by the runs that just resumed; it takes no
new run until it is below the cap again.

DBOS 3.5 has no way to release a slot while a workflow waits (its suspend mode is an Enterprise
feature), so `install` replaces the process's registry of running workflows, which DBOS reads to count
a queue's load, with one that leaves parked runs out. Waiting runs stay registered for everything else.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from dbos import DBOS, SetEnqueueOptions, SetWorkflowID

from eap_schemas.run_queue import LEGACY_RUN_QUEUE_NAME, RUN_QUEUE_NAME, run_queue_partition_key

from eap_worker.config import run_queue_limits
from eap_worker.dbos_private import ActiveWorkflowById, get_active_workflows, set_active_workflows

__all__ = ["install", "link_child", "parked", "register_run_queues", "run_queue_limits", "start_run"]


class _ParkableWorkflows(ActiveWorkflowById):
    """DBOS's registry of this process's running workflows, whose queue counts skip parked runs."""

    def __init__(self) -> None:
        super().__init__()
        self._parked: Counter[str] = Counter()  # workflow id -> waits it is in (parallel waits nest)
        self._parents: dict[str, str] = {}  # child run id -> the run that awaits it

    def _waiting(self) -> set[str]:
        """Parked runs and every run that awaits one of them. Call with the lock held."""
        waiting: set[str] = set()
        for workflow_id in self._parked:
            current: str | None = workflow_id
            while current is not None and current not in waiting:
                waiting.add(current)
                current = self._parents.get(current)
        return waiting

    def count_for_queue(self, queue_name: str) -> int:
        with self._lock:
            waiting = self._waiting()
            return sum(
                1 for key, buckets in self._m.items() if key not in waiting
                for bucket in buckets if bucket is not None and bucket[0] == queue_name
            )

    def count_for_partition(self, queue_name: str, queue_partition_key: str | None) -> int:
        target = (queue_name, queue_partition_key)
        with self._lock:
            waiting = self._waiting()
            return sum(
                1 for key, buckets in self._m.items() if key not in waiting
                for bucket in buckets if bucket == target
            )

    def _remove(self, key: str, bucket: Any) -> None:
        super()._remove(key, bucket)
        with self._lock:
            if key not in self._m:
                self._parents.pop(key, None)

    def park(self, workflow_id: str) -> None:
        with self._lock:
            self._parked[workflow_id] += 1

    def unpark(self, workflow_id: str) -> None:
        with self._lock:
            self._parked[workflow_id] -= 1
            if self._parked[workflow_id] <= 0:
                del self._parked[workflow_id]

    def link(self, child_id: str, parent_id: str) -> None:
        with self._lock:
            self._parents[child_id] = parent_id


_active: _ParkableWorkflows | None = None


def install(dbos: Any) -> None:
    """Make this process's queue counts skip parked runs. After DBOS(...), before DBOS.launch()."""
    global _active
    current = get_active_workflows(dbos)
    if type(current) is not ActiveWorkflowById:
        raise RuntimeError("this DBOS version keeps running workflows differently: eap_worker.run_queue must follow it")
    _active = _ParkableWorkflows()
    set_active_workflows(dbos, _active)


@contextmanager
def parked(run_id: str | None) -> Iterator[None]:
    """For the length of a wait that depends on a person, a clock or another queued run, the run
    (and the runs awaiting it) holds no queue slot. Memory only: safe in workflow code and replay."""
    active = _active
    if active is None or run_id is None:
        yield
        return
    active.park(str(run_id))
    try:
        yield
    finally:
        active.unpark(str(run_id))


def link_child(child_id: str, parent_id: str) -> None:
    """`parent_id` awaits the child run `child_id`: while the child is parked, so is the parent."""
    if _active is not None:
        _active.link(str(child_id), str(parent_id))


def register_run_queues(*, limits: tuple[int, int] | None = None, polling_interval_sec: float = 1.0) -> None:
    """Declare the run queue (partitioned by tenant) and the unpartitioned queue of the previous
    version, which nothing enqueues on any more; it keeps the worker cap, so a backlog left on it
    drains the same way (until then a worker can run up to that cap from each of the two)."""
    worker_cap, tenant_cap = limits or run_queue_limits()
    DBOS.register_queue(
        RUN_QUEUE_NAME,
        worker_concurrency=worker_cap,
        partition_worker_concurrency=tenant_cap,
        polling_interval_sec=polling_interval_sec,
    )
    DBOS.register_queue(
        LEGACY_RUN_QUEUE_NAME, worker_concurrency=worker_cap, polling_interval_sec=polling_interval_sec
    )


async def start_run(workflow: Callable[..., Any], run_id: str, tenant_id: str, *args: Any) -> None:
    """From a workflow: queue `workflow(*args)` as run `run_id` of `tenant_id`, under the caps, on any
    worker. Idempotent per run id (DBOS returns the existing workflow)."""
    with SetWorkflowID(run_id), SetEnqueueOptions(queue_partition_key=run_queue_partition_key(tenant_id)):
        await DBOS.enqueue_workflow_async(RUN_QUEUE_NAME, workflow, *args)
