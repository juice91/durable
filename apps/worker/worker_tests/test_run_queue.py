"""The run queue with a real worker and the real DBOS queue: the per-worker cap, the per-tenant cap, a
waiting run giving its slot back, and runs enqueued before the queue was partitioned."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections.abc import Iterator

import pytest
from dbos import DBOS, SetWorkflowID

from eap_schemas.run_queue import LEGACY_RUN_QUEUE_NAME, RUN_QUEUE_NAME, run_queue_target
from eap_worker import run_queue
from worker_tests.conftest import APP_VERSION, wait_for, wait_terminal
from worker_tests.workflow_run_helpers import (
    cleanup_definitions,
    decide,
    enqueue_workflow_run,
    publish_workflow,
    wait_event,
)

POLL_SETTLE = 1.5  # several queue polls (0.2 s each in this session)


# ------------------------------------------------------------------------------ configuration


def test_defaults(monkeypatch):
    monkeypatch.delenv("EAP_RUN_QUEUE_WORKER_CONCURRENCY", raising=False)
    monkeypatch.delenv("EAP_RUN_QUEUE_TENANT_CONCURRENCY", raising=False)
    assert run_queue.run_queue_limits() == (32, 16)


def test_the_default_tenant_cap_never_exceeds_a_smaller_worker_cap(monkeypatch):
    monkeypatch.setenv("EAP_RUN_QUEUE_WORKER_CONCURRENCY", "4")
    monkeypatch.delenv("EAP_RUN_QUEUE_TENANT_CONCURRENCY", raising=False)
    assert run_queue.run_queue_limits() == (4, 4)


def test_both_caps_are_configurable(monkeypatch):
    monkeypatch.setenv("EAP_RUN_QUEUE_WORKER_CONCURRENCY", "100")
    monkeypatch.setenv("EAP_RUN_QUEUE_TENANT_CONCURRENCY", "7")
    assert run_queue.run_queue_limits() == (100, 7)


@pytest.mark.parametrize(
    ("worker_cap", "tenant_cap", "named"),
    [
        ("0", None, "WORKER"),
        ("1001", None, "WORKER"),
        ("many", None, "WORKER"),
        ("32", "0", "TENANT"),
        ("8", "9", "TENANT"),
        ("32", "x", "TENANT"),
    ],
)
def test_a_bad_cap_fails_the_start(monkeypatch, worker_cap, tenant_cap, named):
    monkeypatch.setenv("EAP_RUN_QUEUE_WORKER_CONCURRENCY", worker_cap)
    if tenant_cap is None:
        monkeypatch.delenv("EAP_RUN_QUEUE_TENANT_CONCURRENCY", raising=False)
    else:
        monkeypatch.setenv("EAP_RUN_QUEUE_TENANT_CONCURRENCY", tenant_cap)
    with pytest.raises(ValueError, match=f"EAP_RUN_QUEUE_{named}_CONCURRENCY"):
        run_queue.run_queue_limits()


def test_the_worker_registers_both_queues_with_the_caps(worker):
    fair = DBOS.retrieve_queue(RUN_QUEUE_NAME)
    legacy = DBOS.retrieve_queue(LEGACY_RUN_QUEUE_NAME)
    assert (fair.worker_concurrency, fair.partition_worker_concurrency) == (32, 16)
    assert (legacy.worker_concurrency, legacy.partition_worker_concurrency) == (32, None)


# ------------------------------------------------------------------------------ a probe workflow


class Holds:
    """Workflows that stay busy until released; records how many run at once, overall and per tenant."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started: list[str] = []
        self.finished: list[str] = []
        self.active: dict[str, str] = {}  # tag -> tenant
        self.max_total = 0
        self.max_per_tenant: dict[str, int] = {}
        self.released: set[str] = set()
        self.release_all = False

    def enter(self, tag: str, tenant: str) -> None:
        with self.lock:
            self.started.append(tag)
            self.active[tag] = tenant
            self.max_total = max(self.max_total, len(self.active))
            mine = sum(1 for t in self.active.values() if t == tenant)
            self.max_per_tenant[tenant] = max(self.max_per_tenant.get(tenant, 0), mine)

    def leave(self, tag: str) -> None:
        with self.lock:
            self.active.pop(tag, None)
            self.finished.append(tag)

    def count(self, tenant: str) -> int:
        with self.lock:
            return sum(1 for t in self.active.values() if t == tenant)


HOLDS = Holds()


async def _hold(tag: str, tenant: str) -> None:
    HOLDS.enter(tag, tenant)
    try:
        while not (HOLDS.release_all or tag in HOLDS.released):
            await asyncio.sleep(0.05)
    finally:
        HOLDS.leave(tag)


@DBOS.workflow(name="test.run_queue_hold")
async def hold_workflow(tag: str, tenant: str) -> str:
    await _hold(tag, tenant)
    return tag


@DBOS.workflow(name="test.run_queue_park")
async def park_workflow(tag: str, tenant: str) -> str:
    """Waits as a run waiting for a person does: parked, until `{tag}` is released."""
    with run_queue.parked(DBOS.workflow_id):
        await _hold(tag, tenant)
    await _hold(f"{tag}:after", tenant)
    return tag


@DBOS.workflow(name="test.run_queue_parent")
async def parent_of_parked_child(tag: str, tenant: str) -> str:
    """A parent awaiting a child run that is waiting for a person."""
    child = f"{DBOS.workflow_id}:child"
    run_queue.link_child(child, DBOS.workflow_id)
    with SetWorkflowID(child):
        handle = await DBOS.start_workflow_async(park_workflow, tag, tenant)
    return await handle.get_result()


@pytest.fixture
def holds(worker) -> Iterator[Holds]:
    global HOLDS
    HOLDS = Holds()
    yield HOLDS
    HOLDS.release_all = True


@pytest.fixture
def caps(worker) -> Iterator:
    """Set (worker cap, tenant cap) on the registered queue, then restore what the worker registered."""
    queue = DBOS.retrieve_queue(RUN_QUEUE_NAME)
    before = (queue.worker_concurrency, queue.partition_worker_concurrency)

    def apply(worker_cap: int, tenant_cap: int) -> None:
        run_queue.register_run_queues(limits=(worker_cap, tenant_cap), polling_interval_sec=0.2)
        time.sleep(POLL_SETTLE)  # the queue thread reads the new limits on its next poll

    yield apply
    run_queue.register_run_queues(limits=before, polling_interval_sec=0.2)


def _enqueue(client, workflow: str, tag: str, tenant: str) -> str:
    workflow_id = f"rq-{tag}-{uuid.uuid4().hex[:8]}"
    client.enqueue(
        {"workflow_name": workflow, "workflow_id": workflow_id, "app_version": APP_VERSION,
         **run_queue_target(tenant)},
        tag, tenant,
    )
    return workflow_id


def _finish(client, holds: Holds, ids: list[str]) -> None:
    holds.release_all = True
    for workflow_id in ids:
        client.retrieve_workflow(workflow_id).get_result()


# ------------------------------------------------------------------------------ the caps


def test_a_flooding_tenant_stays_at_its_cap_while_another_tenant_starts(client, caps, holds):
    caps(4, 2)
    flood = [_enqueue(client, "test.run_queue_hold", f"a{i}", "t_flood") for i in range(6)]
    wait_for(lambda: holds.count("t_flood") == 2, what="the flooding tenant at its cap")
    other = _enqueue(client, "test.run_queue_hold", "b0", "t_quiet")  # behind the whole flood
    wait_for(lambda: "b0" in holds.started, what="the other tenant's run to start")
    time.sleep(POLL_SETTLE)  # slots are free (4 - 3), yet the flooding tenant may not take them
    assert holds.count("t_flood") == 2 and holds.finished == []
    _finish(client, holds, [*flood, other])
    assert holds.max_per_tenant == {"t_flood": 2, "t_quiet": 1}


def test_one_worker_never_runs_more_than_its_cap(client, caps, holds):
    caps(3, 2)
    ids = [_enqueue(client, "test.run_queue_hold", f"{t}{i}", f"t_{t}") for t in "abc" for i in range(3)]
    wait_for(lambda: len(holds.active) == 3, what="the worker at its cap")
    time.sleep(POLL_SETTLE)
    assert len(holds.active) == 3 and len(holds.started) == 3
    _finish(client, holds, ids)
    assert holds.max_total == 3 and len(holds.finished) == 9


def test_a_waiting_run_gives_its_slot_back_and_takes_it_again_when_it_goes_on(client, caps, holds):
    caps(1, 1)
    waiting = _enqueue(client, "test.run_queue_park", "w", "t_a")
    wait_for(lambda: "w" in holds.started, what="the waiting run")
    next_run = _enqueue(client, "test.run_queue_hold", "n", "t_a")
    wait_for(lambda: "n" in holds.started, what="a run to start while the first one waits")
    holds.released.add("w")  # the first run goes on: it counts against the caps again
    wait_for(lambda: "w:after" in holds.started, what="the first run to go on")
    blocked = _enqueue(client, "test.run_queue_hold", "x", "t_a")
    holds.released.add("n")
    client.retrieve_workflow(next_run).get_result()
    time.sleep(POLL_SETTLE)
    assert "x" not in holds.started
    _finish(client, holds, [waiting, blocked])
    assert "x" in holds.finished


def test_a_parent_of_a_waiting_child_run_gives_its_slot_back(client, caps, holds):
    caps(1, 1)
    parent = _enqueue(client, "test.run_queue_parent", "p", "t_a")
    wait_for(lambda: "p" in holds.started, what="the child run")
    other = _enqueue(client, "test.run_queue_hold", "n", "t_a")
    wait_for(lambda: "n" in holds.started, what="a run to start while the parent's child waits")
    _finish(client, holds, [parent, other])


def test_a_run_waiting_for_approval_does_not_block_its_tenant(worker, client, tenant, caps):
    caps(1, 1)
    approval = {
        "name": "Wait", "input_schema": {"type": "object"}, "start": "ok",
        "steps": [{"id": "ok", "type": "approval", "prompt": "Go?", "timeout_hours": 1}],
    }
    quick = {
        "name": "Quick", "input_schema": {"type": "object"}, "start": "now",
        "steps": [{"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}],
    }
    try:
        ids = []
        for spec in (approval, quick):
            workflow_id, version_id = publish_workflow(worker.engine, tenant, spec)
            ids.append(enqueue_workflow_run(
                client, worker.run_store, tenant_id=tenant, workflow_id=workflow_id, version_id=version_id,
                input_value={}, app_version=APP_VERSION,
            ))
            if spec is approval:
                wait_event(worker.engine, ids[0], "step:ok:waiting")
        assert wait_terminal(worker.run_store, tenant, ids[1])["status"] == "completed"
        decide(worker.event_log, client, tenant_id=tenant, run_id=ids[0], step_id="ok")
        assert wait_terminal(worker.run_store, tenant, ids[0])["status"] == "completed"
    finally:
        cleanup_definitions(worker.engine, tenant)


# ------------------------------------------------------------------------------ the upgrade


def test_runs_enqueued_before_the_queue_was_partitioned_still_drain(client, holds):
    workflow_id = f"rq-legacy-{uuid.uuid4().hex[:8]}"
    client.enqueue(  # as the API of the previous version enqueued: the old queue, no partition key
        {"queue_name": LEGACY_RUN_QUEUE_NAME, "workflow_name": "test.run_queue_hold",
         "workflow_id": workflow_id, "app_version": APP_VERSION},
        "old", "t_a",
    )
    holds.release_all = True
    assert client.retrieve_workflow(workflow_id).get_result() == "old"


def test_the_worker_enqueues_a_run_in_its_tenants_partition(worker, client, holds):
    """`start_run` (schedules, the external sweep): queued under the caps, not started in place."""
    run_id = f"rq-start-{uuid.uuid4().hex[:8]}"
    holds.release_all = True

    @DBOS.workflow(name=f"test.run_queue_starter.{run_id}")
    async def starter() -> None:
        await run_queue.start_run(hold_workflow, run_id, "t_a", "s", "t_a")

    async def go() -> None:
        handle = await DBOS.start_workflow_async(starter)
        await handle.get_result()

    asyncio.run(go())
    assert client.retrieve_workflow(run_id).get_result() == "s"
    (status,) = client.list_workflows(workflow_ids=[run_id])
    assert (status.queue_name, status.queue_partition_key) == (RUN_QUEUE_NAME, "t_a")
