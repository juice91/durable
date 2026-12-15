"""A recorded run whose hand-off to DBOS was lost is launched as recorded by `eap.stranded_runs`, not closed.

The API records a run and then enqueues its workflow; these tests record the row only (the crash between the two),
make it look old, and run the sweep. Ages are made by moving the run's timestamps back.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from dbos import DBOS
from sqlalchemy import text

from eap_run_store import CANCEL_EVENT_KEY, RUN_STRANDED_ERROR
from eap_run_store.handoff_relaunch import RELAUNCH_AUDIT_ACTION, HandoffStore
from eap_schemas.run_queue import RUN_QUEUE_NAME

# Imported at collection, so the workflow is registered before the session worker launches DBOS.
from eap_worker import stranded_runs as sweeper
from eap_worker.config import KB_INGEST_QUEUE_NAME
from eap_worker.run_handoff import enqueue_request, hand_off
from eap_worker.stranded_runs import stranded_runs
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, wait_for, wait_terminal
from worker_tests.workflow_run_helpers import agent_spec, cleanup_definitions, publish_agent, publish_workflow
from eap_schemas.run_options import RunOptions

CONTEXT = {
    "grace_seconds": 300, "missing_grace_seconds": 900, "limit": 1000,
    "handoff_grace_seconds": 60, "handoff_attempts": 3, "handoff_limit": 20,
}
WORKFLOW_SPEC = {
    "name": "w", "input_schema": {"type": "object"}, "start": "t",
    "steps": [{"id": "t", "type": "tool", "tool_id": "clock.now", "input": {}}],
}


def sweep(**context) -> dict[str, int]:
    return DBOS.start_workflow(stranded_runs, datetime.now(timezone.utc), {**CONTEXT, **context}).get_result()


@pytest.fixture
def age(worker):
    def move(run_id, seconds: int = 120) -> None:
        with worker.engine.begin() as conn:
            conn.execute(
                text("UPDATE runs SET updated_at = now() - make_interval(secs => :s) WHERE id = :r"),
                {"s": seconds, "r": str(run_id)},
            )

    return move


def relaunch_audits(worker, run_id) -> list[dict]:
    with worker.engine.connect() as conn:
        return [
            dict(r._mapping) for r in conn.execute(
                text("SELECT actor_subject, outcome, detail FROM audit_log WHERE run_id = :r AND action = :a"),
                {"r": str(run_id), "a": RELAUNCH_AUDIT_ACTION},
            )
        ]


def workflows_of(client, run_id) -> list:
    return client.list_workflows(workflow_ids=[str(run_id)], load_input=False, load_output=False)


def ends(worker, run_id) -> list:
    return [e for e in event_rows(worker.engine, run_id) if e[1] == "end"]


@pytest.fixture
def agent(worker, tenant):
    agent_id = publish_agent(worker.engine, tenant, agent_spec())
    yield agent_id
    cleanup_definitions(worker.engine, tenant)


def record_agent_run(worker, tenant, agent_id) -> uuid.UUID:
    run_id = uuid.uuid4()
    worker.run_store.create_run(tenant, uuid.UUID(agent_id), 1, "hi", run_id)
    return run_id


# --------------------------------------------------------------------------- where it is enqueued


@pytest.mark.parametrize(
    ("kind", "fields", "queue", "partition"),
    [
        ("agent", {"agent_id": "a", "version": 1, "spec_json": "{}"}, RUN_QUEUE_NAME, "t_acme"),
        ("workflow", {"workflow_version_id": "v"}, RUN_QUEUE_NAME, "t_acme"),
        ("tool", {"tool_id": "clock.now"}, RUN_QUEUE_NAME, "t_acme"),
        ("eval", {}, RUN_QUEUE_NAME, "t_acme"),
        ("kb_ingest", {"knowledge_base_id": "kb"}, KB_INGEST_QUEUE_NAME, "t_acme:kb"),
    ],
)
def test_every_hand_off_names_the_partition_key_of_its_queue(kind, fields, queue, partition):
    """DBOS never dequeues an enqueue on a partitioned queue that has no partition key."""
    handoff = {"kind": kind, "run_id": str(uuid.uuid4()), "tenant_id": "t_acme", "input": "{}", **fields}
    options, _ = enqueue_request(handoff, APP_VERSION)
    assert (options["queue_name"], options["queue_partition_key"]) == (queue, partition)


# --------------------------------------------------------------------------- launched once, and completes


def test_a_recorded_agent_run_with_no_workflow_is_launched_once_after_the_grace(worker, client, tenant, agent, age):
    run_id = record_agent_run(worker, tenant, agent)
    age(run_id, 120)
    assert workflows_of(client, run_id) == []

    assert sweep()["relaunched"] == 1
    run = wait_terminal(worker.run_store, tenant, run_id)
    assert run["status"] == "completed" and run["output"] == "Echo: hi"
    assert len(workflows_of(client, run_id)) == 1 and len(ends(worker, run_id)) == 1
    audits = relaunch_audits(worker, run_id)
    assert [(a["actor_subject"], a["outcome"], a["detail"]) for a in audits] == [
        ("system:stranded-runs", "success", {"reason": "handoff_lost", "count": 1})
    ]
    assert sweep()["relaunched"] == 0  # a finished run is left alone
    assert len(relaunch_audits(worker, run_id)) == 1


def test_a_recorded_workflow_run_and_a_tool_run_are_launched_too(worker, tenant, age):
    workflow_id, _ = publish_workflow(worker.engine, tenant, WORKFLOW_SPEC)
    workflow_run, tool_run = uuid.uuid4(), uuid.uuid4()
    try:
        worker.run_store.create_workflow_run(tenant, workflow_id, 1, "{}", workflow_run)
        worker.run_store.create_tool_run(tenant, "clock.now", "{}", tool_run)
        age(workflow_run)
        age(tool_run)
        assert sweep()["relaunched"] == 2
        for run_id in (workflow_run, tool_run):
            assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed", run_id
            assert len(relaunch_audits(worker, run_id)) == 1
    finally:
        cleanup_definitions(worker.engine, tenant)


def test_a_draft_test_run_is_launched_from_its_recorded_snapshot(worker, tenant, agent, age):
    spec = agent_spec(name="Draft")
    run_id = uuid.uuid4()
    worker.run_store.create_run(tenant, uuid.UUID(agent), None, "hi", run_id, options=RunOptions(draft_spec=spec))
    age(run_id)
    assert sweep()["relaunched"] == 1
    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed"


# --------------------------------------------------------------------------- left alone


def test_a_run_inside_the_grace_is_untouched(worker, client, tenant, agent, age):
    run_id = record_agent_run(worker, tenant, agent)
    age(run_id, 30)
    counts = sweep()
    assert counts["relaunched"] == 0 and counts["found"] == 0
    assert worker.run_store.get_run(tenant, run_id)["status"] == "queued"
    assert workflows_of(client, run_id) == [] and relaunch_audits(worker, run_id) == []


def test_a_run_the_client_cancelled_is_not_relaunched(worker, client, tenant, agent, age):
    run_id = record_agent_run(worker, tenant, agent)
    worker.event_log.append(tenant, run_id, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "test"})
    age(run_id)
    assert sweep()["relaunched"] == 0
    assert workflows_of(client, run_id) == [] and relaunch_audits(worker, run_id) == []


def test_a_child_run_of_an_unfinished_parent_is_not_relaunched(worker, client, tenant, agent, age):
    workflow_id, _ = publish_workflow(worker.engine, tenant, WORKFLOW_SPEC)
    parent, child = uuid.uuid4(), uuid.uuid4()
    try:
        worker.run_store.create_workflow_run(tenant, workflow_id, 1, "{}", parent)
        worker.run_store.create_child_agent_run(tenant, agent, 1, "hi", child, parent, "ask")
        age(child)  # the parent is recorded and unfinished: it creates its children before it starts them
        assert sweep()["relaunched"] == 0
        assert workflows_of(client, child) == [] and relaunch_audits(worker, child) == []
    finally:
        cleanup_definitions(worker.engine, tenant)


def test_a_run_whose_workflow_exists_is_not_relaunched(worker, client, tenant, agent, age):
    """A queued run DBOS knows is a queue backlog, not a lost hand-off."""
    run_id = enqueue_run(
        client, worker.run_store, tenant_id=tenant, spec=agent_spec(), input_text="hi", app_version="never-served",
        agent_id=uuid.UUID(agent),
    )
    age(run_id)
    assert sweep()["relaunched"] == 0
    assert len(workflows_of(client, run_id)) == 1 and relaunch_audits(worker, run_id) == []


def test_zero_attempts_turns_the_launch_off(worker, tenant, agent, age):
    run_id = record_agent_run(worker, tenant, agent)
    age(run_id)
    assert sweep(handoff_attempts=0)["relaunched"] == 0
    assert worker.run_store.get_run(tenant, run_id)["status"] == "queued"


# --------------------------------------------------------------------------- one workflow


def test_two_sweep_ticks_and_a_client_retry_make_one_workflow(worker, client, tenant, agent, age):
    run_id = record_agent_run(worker, tenant, agent)
    age(run_id)
    results: list[dict[str, int]] = []
    start = threading.Barrier(3)

    def tick():
        start.wait()
        results.append(sweep())

    def client_retry():
        start.wait()  # the same enqueue the API's retry makes
        enqueue_run(
            client, worker.run_store, tenant_id=tenant, spec=agent_spec(), input_text="hi", app_version=APP_VERSION,
            run_id=run_id, agent_id=uuid.UUID(agent), create_row=False,
        )

    threads = [threading.Thread(target=fn) for fn in (tick, tick, client_retry)]
    [t.start() for t in threads]
    [t.join(timeout=120) for t in threads]
    assert len(results) == 2
    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed"
    assert len(workflows_of(client, run_id)) == 1 and len(ends(worker, run_id)) == 1
    assert len(relaunch_audits(worker, run_id)) <= 1  # the claim is under the run's lock: the second tick sees it


def test_the_same_hand_off_twice_attaches_to_one_workflow(worker, client, tenant, agent, age):
    run_id = record_agent_run(worker, tenant, agent)
    age(run_id)
    handoff = HandoffStore(worker.engine).claim_relaunch(
        tenant, str(run_id), grace=timedelta(seconds=60), until=timedelta(seconds=900), max_attempts=3
    )
    assert handoff is not None and handoff["kind"] == "agent" and handoff["version"] == 1
    hand_off(handoff)
    hand_off(handoff)
    assert wait_terminal(worker.run_store, tenant, run_id)["status"] == "completed"
    assert len(workflows_of(client, run_id)) == 1 and len(ends(worker, run_id)) == 1


# --------------------------------------------------------------------------- the last resort


def test_after_the_attempts_the_run_is_still_closed_as_failed(worker, client, tenant, agent, age, monkeypatch):
    def refuse(_handoff):
        raise RuntimeError("the system database is down")

    monkeypatch.setattr(sweeper, "hand_off", refuse)
    run_id = record_agent_run(worker, tenant, agent)
    age(run_id)

    counts = sweep(handoff_attempts=1)
    assert counts["relaunched"] == 0 and counts["relaunch_failed"] == 1
    assert worker.run_store.get_run(tenant, run_id)["status"] == "queued"
    assert len(relaunch_audits(worker, run_id)) == 1
    assert sweep(handoff_attempts=1)["relaunch_failed"] == 0  # attempts used: no second try

    age(run_id, 1000)  # the missing grace passes: the old close
    sweep(handoff_attempts=1)
    run = worker.run_store.get_run(tenant, run_id)
    assert run["status"] == "failed" and run["error"] == RUN_STRANDED_ERROR
    assert workflows_of(client, run_id) == []


def test_attempts_are_counted_and_spaced_by_the_grace(worker, tenant, agent, age):
    """Store level, with a grace of 3 s: the second claim polls until the first one is that old."""
    store = HandoffStore(worker.engine)
    run_id = record_agent_run(worker, tenant, agent)
    age(run_id)
    grace, until = timedelta(seconds=3), timedelta(seconds=900)

    def claim():
        return store.claim_relaunch(tenant, str(run_id), grace=grace, until=until, max_attempts=2)

    first = claim()
    assert first is not None and first["attempt"] == 1
    assert claim() is None  # the last claim is younger than the grace
    second = wait_for(claim, timeout=30, what="the second claim")
    assert second["attempt"] == 2
    assert wait_for(lambda: not store.find_unhanded(grace, until, 2, 10), timeout=30, what="no candidates left")
    assert [a["detail"]["count"] for a in relaunch_audits(worker, run_id)] == [1, 2]
    assert claim() is None
