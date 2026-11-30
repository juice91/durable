"""A worker killed between a source run's end and the start of the subscribed turn: the next worker delivers it
exactly once. Real subprocesses, always stopped in `finally`."""

from __future__ import annotations

import uuid

import pytest
from eap_db.testing import delete_tenant_rows

from eap_run_store import RunSubscriptionStore
from eap_schemas.run_subscriptions import subscription_turn_run_id
from worker_tests.conftest import event_rows, wait_terminal
from worker_tests.subscription_api import api  # noqa: F401 - fixture
from worker_tests.test_crash_recovery import WorkerProcess, _env, crash_schema  # noqa: F401 - fixture
from worker_tests.test_run_subscriptions import Bot

TICK = {"EAP_RUN_SUBSCRIPTIONS_TICK": "* * * * * *"}  # every second, in the subprocess only


@pytest.fixture
def bot(worker, tenant, api):  # the subprocess workers inherit the API's address from the environment
    yield Bot(worker, None, tenant)
    from worker_tests.workflow_run_helpers import cleanup_definitions

    with worker.engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "run_subscription_deliveries", "run_subscriptions", "audit_log")
    cleanup_definitions(worker.engine, tenant)


@pytest.mark.parametrize(
    "crash_at",
    [
        "after_run_subscription_turn",  # the turn run is committed, the delivery step is not checkpointed
        "before_run_subscription_start",  # the step is checkpointed, the turn is not enqueued
    ],
)
def test_a_kill_before_the_turn_is_enqueued_still_starts_it_exactly_once(
    worker, tenant, bot, crash_schema, tmp_path, crash_at
):
    executor_id = f"sub-crash-{uuid.uuid4().hex[:8]}"
    sub = bot.subscribe()
    source = bot.finished()  # the status is written; nothing has been delivered
    turn_id = subscription_turn_run_id(sub["id"], source)
    procs: list[WorkerProcess] = []
    try:
        extra = TICK | {"EAP_CRASH_AT": crash_at, "EAP_CRASH_MARKER": str(tmp_path / "marker")}
        first = WorkerProcess(_env(crash_schema, executor_id, **extra), tmp_path / "worker1.log")
        procs.append(first)
        assert first.wait_exit() == 137, (tmp_path / "worker1.log").read_text()
        assert worker.run_store.get_run(tenant, turn_id)["status"] == "queued"

        procs.append(WorkerProcess(_env(crash_schema, executor_id, **TICK), tmp_path / "worker2.log"))
        row = wait_terminal(worker.run_store, tenant, turn_id, timeout=120)
        assert row["status"] == "completed", (row["error"], (tmp_path / "worker2.log").read_text()[-3000:])
        assert [t["id"] for t in bot.turns()] == [str(turn_id)]
        assert [e[2] for e in event_rows(worker.engine, turn_id)].count("run_started") == 1
        links = [e for e in event_rows(worker.engine, source) if e[2] == "subscription_delivery"]
        assert len(links) == 1
        assert [d["state"] for d in RunSubscriptionStore(worker.engine).deliveries(tenant)] == ["started"]
    finally:
        for proc in procs:
            proc.kill()
