"""`python -m eap_worker.restore_quiesce` and the worker's refusal to start while a restore is quiesced."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import column, create_engine, select, table, text, update
from sqlalchemy.exc import OperationalError

from eap_run_store import RestoreQuiesceStore, RunStore, ScheduleStore
from eap_schemas.run_queue import run_queue_target
from eap_worker import attachments, restore_quiesce
from eap_worker import runtime as worker_runtime
from eap_worker.config import WorkerSettings
from eap_worker.stranded_runs import find_stranded_step, finish_stranded_step
from worker_tests.conftest import APP_DB_URL, DBOS_DB_URL, drop_schema, event_rows, new_schema

SA_DBOS_URL = DBOS_DB_URL.replace("postgresql://", "postgresql+psycopg://", 1)


@pytest.fixture(scope="module")
def dbos_schema():
    """A DBOS system schema nothing runs on, so what is queued in it stays queued."""
    schema = new_schema("eap_test_restore")
    subprocess.run(
        [str(Path(sys.executable).parent / "dbos"), "migrate", "--sys-db-url", SA_DBOS_URL, "--schema", schema],
        check=True, capture_output=True, timeout=120,
    )
    yield schema
    drop_schema(schema)


@pytest.fixture
def settings(worker_settings, dbos_schema):
    """Worker settings that name the throwaway schema. `app.launch` configures the process's runtime and blob store from
    its settings before it refuses to start, so both are put back: nothing here may keep naming a schema that is dropped
    after this module, least of all the session worker the later tests use."""
    runtime, blobs = worker_runtime._runtime, attachments._store
    yield replace(worker_settings, dbos_system_schema=dbos_schema, executor_id="restore-test")
    left = worker_runtime._runtime
    worker_runtime._runtime, attachments._store = runtime, blobs
    if left is not None and left is not runtime:
        left.engine.dispose()


@pytest.fixture
def engine():
    eng = create_engine(APP_DB_URL)
    yield eng
    with eng.begin() as conn:
        conn.execute(text("DELETE FROM restore_quiesce"))
    eng.dispose()


def _workflow_status(schema: str):
    """DBOS's own table in the test's system schema (SQLAlchemy quotes the schema name)."""
    return table("workflow_status", column("workflow_uuid"), column("status"), schema=schema)


def _statuses(schema: str) -> dict[str, str]:
    eng = create_engine(SA_DBOS_URL)
    try:
        with eng.connect() as conn:
            found = _workflow_status(schema)
            rows = conn.execute(select(found.c.workflow_uuid, found.c.status)).all()
    finally:
        eng.dispose()
    return {r.workflow_uuid: r.status for r in rows}


def _set_status(schema: str, workflow_id: str, status: str) -> None:
    eng = create_engine(SA_DBOS_URL)
    try:
        with eng.begin() as conn:
            found = _workflow_status(schema)
            conn.execute(update(found).where(found.c.workflow_uuid == workflow_id).values(status=status))
    finally:
        eng.dispose()


def _enqueue(settings: WorkerSettings, workflow_id: str, tenant: str) -> None:
    from dbos import DBOSClient

    client = DBOSClient(
        system_database_url=settings.dbos_system_database_url, dbos_system_schema=settings.dbos_system_schema
    )
    try:
        client.enqueue(
            {**run_queue_target(tenant), "workflow_name": "eap.workflow_run", "workflow_id": workflow_id,
             "app_version": settings.app_version},
            workflow_id, tenant, str(uuid.uuid4()), "{}",
        )
    finally:
        client.destroy()


def test_every_unfinished_workflow_is_cancelled_and_reported(settings, engine):
    tenant = f"t_{uuid.uuid4().hex[:10]}"
    queued, pending, finished = (str(uuid.uuid4()) for _ in range(3))
    for workflow_id in (queued, pending, finished):
        _enqueue(settings, workflow_id, tenant)
    _set_status(settings.dbos_system_schema, pending, "PENDING")
    _set_status(settings.dbos_system_schema, finished, "SUCCESS")
    RunStore(engine).create_workflow_run(tenant, uuid.uuid4(), 1, "{}", uuid.UUID(queued))

    report = restore_quiesce.enter(settings, tenant_id=tenant)

    after = _statuses(settings.dbos_system_schema)
    assert (after[queued], after[pending], after[finished]) == ("CANCELLED", "CANCELLED", "SUCCESS")
    cancelled = {w["workflow_id"]: w for w in report["workflows_cancelled"]}
    assert set(cancelled) == {queued, pending}
    assert (cancelled[pending]["status"], cancelled[pending]["name"]) == ("PENDING", "eap.workflow_run")
    assert [r["run_id"] for r in report["runs_flagged"]] == [queued]
    assert RunStore(engine).get_run(tenant, uuid.UUID(queued))["status"] == "needs_attention"
    assert RestoreQuiesceStore(engine).active() is not None


def test_the_platform_is_quiesced_even_when_the_system_database_cannot_be_reached(settings, engine):
    broken = replace(settings, dbos_system_database_url="postgresql://eap_dbos:x@127.0.0.1:1/eap_dbos")
    with pytest.raises(Exception):
        restore_quiesce.enter(broken)
    assert RestoreQuiesceStore(engine).active() is not None


def test_release_resumes_schedules_at_their_next_time_after_now(settings, engine):
    tenant = f"t_{uuid.uuid4().hex[:10]}"
    schedules = ScheduleStore(engine)
    missed = datetime.now(timezone.utc) - timedelta(days=3)
    row = schedules.create(tenant, str(uuid.uuid4()), name="daily", cron="0 8 * * *", input={}, next_fire_at=missed)
    restore_quiesce.enter(settings, tenant_id=tenant)

    released = restore_quiesce.release(settings)

    assert released["schedules_resumed"] == [row["id"]]
    assert schedules.get(tenant, row["id"])["next_fire_at"] > datetime.now(timezone.utc)
    assert RestoreQuiesceStore(engine).active() is None


def test_the_command_prints_json_and_says_whether_it_is_quiesced(settings, engine, monkeypatch, capsys):
    monkeypatch.setattr(WorkerSettings, "from_env", classmethod(lambda cls: settings))

    assert restore_quiesce.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out) == {"quiesced": False}
    RestoreQuiesceStore(engine).begin()
    assert restore_quiesce.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["quiesced"] is True
    assert restore_quiesce.main(["release", "--keep-schedules-paused"]) == 0
    assert json.loads(capsys.readouterr().out)["released"] is True
    # Nothing to release is a failure: the operator is looking at the wrong database.
    assert restore_quiesce.main(["release"]) == 1


def test_a_worker_does_not_start_while_the_platform_is_quiesced(settings, engine, monkeypatch):
    from eap_worker import app

    RestoreQuiesceStore(engine).begin()
    launched = []
    monkeypatch.setattr(app.DBOS, "launch", lambda: launched.append(True))

    with pytest.raises(restore_quiesce.RestoreQuiescedError, match="restore.sh release"):
        app.launch(settings)

    assert launched == []


def test_after_the_release_the_stranded_runs_sweep_leaves_flagged_runs_alone(worker, settings, engine):
    tenant = f"t_{uuid.uuid4().hex[:10]}"
    run_id = uuid.uuid4()
    runs = RunStore(engine)
    runs.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", run_id)
    restore_quiesce.enter(settings, tenant_id=tenant)
    restore_quiesce.release(settings)
    with engine.begin() as conn:  # long past every grace
        conn.execute(text("UPDATE runs SET updated_at = now() - interval '1 day' WHERE tenant_id = :t"), {"t": tenant})
    before = (runs.get_run(tenant, run_id), event_rows(engine, run_id))
    assert before[0]["status"] == "needs_attention"

    found = find_stranded_step(1, 1, 10_000)
    written = finish_stranded_step(tenant, str(run_id), 1)

    assert str(run_id) not in {item["run_id"] for item in found}
    assert written is None
    assert (runs.get_run(tenant, run_id), event_rows(engine, run_id)) == before


def _unreachable(self):
    raise OperationalError("SELECT", {}, psycopg.OperationalError("connection refused"))


def test_a_worker_does_not_start_when_it_cannot_read_whether_it_is_quiesced(settings, monkeypatch):
    from eap_worker import app

    monkeypatch.setattr(RestoreQuiesceStore, "active", _unreachable)
    launched = []
    monkeypatch.setattr(app.DBOS, "launch", lambda: launched.append(True))

    with pytest.raises(OperationalError):
        app.launch(settings)

    assert launched == []
