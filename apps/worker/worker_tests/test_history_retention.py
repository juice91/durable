"""Workflow history retention (eap_worker.history_retention): old finished DBOS workflows are deleted, nothing that is
unfinished, young or still needed is."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from dbos import DBOS, SetWorkflowID
from sqlalchemy import text

from eap_worker import history_retention as hr
from eap_worker.audit_retention import audit_retention
from worker_tests.history_helpers import age, history, set_status, sql


def finished(worker, workflow_id: str | None = None) -> str:
    """A finished workflow with one payload-bearing result, under a unique id."""
    workflow_id = workflow_id or f"history-test-{uuid.uuid4().hex}"
    with SetWorkflowID(workflow_id):
        DBOS.start_workflow(audit_retention, datetime.now(timezone.utc), {}).get_result()
    return workflow_id


def exists(workflow_id: str) -> bool:
    return bool(DBOS.list_workflows(workflow_ids=[workflow_id], load_input=False, load_output=False))


def sweep(days: int = 30, **bounds) -> dict:
    return hr.sweep(days, datetime.now(timezone.utc), hr.delete_batch, **bounds)


@pytest.fixture(autouse=True)
def _old_ones_gone(worker):
    sweep()  # whatever an earlier test left old
    yield
    sweep()


def test_only_finished_workflows_older_than_the_cutoff_are_deleted(worker, worker_settings):
    schema = worker_settings.dbos_system_schema
    old = {status: finished(worker) for status in ("SUCCESS", "ERROR", "CANCELLED")}
    unfinished = {status: finished(worker) for status in ("PENDING", "ENQUEUED", "DELAYED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED")}
    for status, workflow_id in {**old, **unfinished}.items():
        age(schema, workflow_id, 40)
        set_status(schema, workflow_id, status)
    young = finished(worker)
    age(schema, young, 5)
    try:
        summary = sweep()

        assert summary["deleted"] == 3 and summary["complete"]
        assert [exists(w) for w in old.values()] == [False] * 3
        assert all(history(schema, w) == [] for w in old.values())
        assert all(exists(w) for w in [*unfinished.values(), young])
    finally:
        for workflow_id in unfinished.values():
            set_status(schema, workflow_id, "SUCCESS")


def test_a_workflow_started_long_ago_that_finished_recently_stays(worker, worker_settings):
    schema = worker_settings.dbos_system_schema
    workflow_id = finished(worker)
    age(schema, workflow_id, 40)
    sql(f"UPDATE {schema}.workflow_status SET completed_at = (extract(epoch FROM now()) * 1000)::bigint"
        " WHERE workflow_uuid = :w", w=workflow_id)

    assert sweep()["deleted"] == 0 and exists(workflow_id)


def test_a_child_of_an_unfinished_parent_stays(worker, worker_settings):
    schema = worker_settings.dbos_system_schema
    parent, middle, child = finished(worker), finished(worker), finished(worker)
    for workflow_id, above in ((middle, parent), (child, middle)):
        sql(f"UPDATE {schema}.workflow_status SET parent_workflow_id = :p WHERE workflow_uuid = :w",
            p=above, w=workflow_id)
    for workflow_id in (parent, middle, child):
        age(schema, workflow_id, 40)
    set_status(schema, parent, "PENDING")
    try:
        assert sweep()["deleted"] == 0
        assert exists(middle) and exists(child)
    finally:
        set_status(schema, parent, "SUCCESS")
    assert sweep()["deleted"] == 3


def test_the_workflow_of_an_unfinished_run_stays(worker, worker_settings, tenant):
    """Deleted, the run sweeps would take it for never started and run it again."""
    schema = worker_settings.dbos_system_schema
    run_id = uuid.uuid4()
    worker.run_store.create_run(tenant, uuid.uuid4(), 1, "hi", run_id)
    for workflow_id in (str(run_id), f"{run_id}:memory-observe"):
        finished(worker, workflow_id)
        age(schema, workflow_id, 40)

    assert sweep()["deleted"] == 0

    with worker.engine.begin() as conn:
        conn.execute(text("UPDATE runs SET status = 'failed' WHERE id = :r"), {"r": str(run_id)})
    assert sweep()["deleted"] == 2


def test_batches_are_bounded_and_one_that_must_stay_does_not_stall_the_rest(worker, worker_settings):
    schema = worker_settings.dbos_system_schema
    parent, held = finished(worker), finished(worker)
    sql(f"UPDATE {schema}.workflow_status SET parent_workflow_id = :p WHERE workflow_uuid = :w", p=parent, w=held)
    set_status(schema, parent, "PENDING")
    others = [finished(worker) for _ in range(3)]
    for days, workflow_id in zip((60, 50, 45, 40), [held, *others]):
        age(schema, workflow_id, days)
    try:
        first = sweep(batch_size=2, max_batches=1)
        assert (first["deleted"], first["batches"], first["complete"]) == (1, 1, False)
        rest = sweep(batch_size=1)
        assert rest["deleted"] == 2 and rest["skipped"] == 1 and rest["complete"]
        assert exists(held)
    finally:
        set_status(schema, parent, "SUCCESS")


def test_the_scheduled_workflow_sweeps_and_reports_counts_only(worker, worker_settings):
    schema = worker_settings.dbos_system_schema
    old = finished(worker)
    age(schema, old, 40)

    summary = DBOS.start_workflow(hr.history_retention, datetime.now(timezone.utc), {"days": 30}).get_result()

    assert summary["deleted"] == 1 and not exists(old)
    assert set(summary) == {"scheduled_at", "cutoff", "complete", "batches", "deleted", "skipped"}
    assert DBOS.start_workflow(hr.history_retention, datetime.now(timezone.utc), {}).get_result() == {"skipped": True}


def test_a_deleted_workflow_reads_as_absent(worker, worker_settings, client):
    schema = worker_settings.dbos_system_schema
    old = finished(worker)
    age(schema, old, 40)
    sweep()

    assert client.list_workflows(workflow_ids=[old]) == []
    assert client.list_workflow_steps(old) == []
    client.cancel_workflow(old, cancel_children=True)  # a late cancel is a no-op


@pytest.mark.parametrize("value", [None, "", "keep", "off"])
def test_unset_keep_and_off_delete_nothing(worker, value):
    env = {} if value is None else {hr.DAYS_ENV: value}
    config = hr.HistoryRetentionConfig.from_env(env)
    assert config.days is None
    hr.apply_history_retention_schedule(hr.HistoryRetentionConfig(days=30))
    assert hr.apply_history_retention_schedule(config) == "removed"
    assert DBOS.get_schedule(hr.SCHEDULE_NAME) is None


def test_days_schedule_the_sweep_and_a_bad_value_is_refused(worker):
    config = hr.HistoryRetentionConfig.from_env({hr.DAYS_ENV: "14"})
    try:
        assert hr.apply_history_retention_schedule(config) == "applied"
        assert DBOS.get_schedule(hr.SCHEDULE_NAME)["context"] == {"days": 14}
    finally:
        hr.apply_history_retention_schedule(hr.HistoryRetentionConfig(days=None))
    for bad in ("0", "-3", "36501", "soon"):
        with pytest.raises(ValueError, match="EAP_DBOS_HISTORY_RETENTION_DAYS"):
            hr.HistoryRetentionConfig.from_env({hr.DAYS_ENV: bad})
