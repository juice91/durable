"""A versioned deploy (deploy/scripts/up.sh, an incompatible release): workers of two application versions on one DBOS
system database and run queue. Each runs only its own version's runs, the new one is the latest, a restarted old one
stays old, and a dead executor is taken over only by a worker of its version."""

from __future__ import annotations

import os
import uuid

import pytest
from dbos import DBOSClient
from sqlalchemy import create_engine, text

from eap_worker import versions
from eap_worker.config import WorkerSettings
from worker_tests.conftest import (
    DBOS_DB_URL,
    drop_schema,
    enqueue_run,
    event_rows,
    new_schema,
    ticket_spec,
    wait_for,
    wait_terminal,
)
from worker_tests.test_crash_recovery import WorkerProcess, _env
from worker_tests.test_tool_approval import gated_spec
from worker_tests.test_tool_approval_crash import PROMPT, _approve, _waiting_call

OLD, NEW = "v-old000000000", "v-new000000000"
FAST_TAKEOVER = {
    "EAP_EXECUTOR_HEARTBEAT_SECONDS": "0.5",
    "EAP_EXECUTOR_STALE_SECONDS": "6",
    "EAP_EXECUTOR_SWEEP_SECONDS": "0.5",
}


class Deployment:
    """The worker processes of one test and the DBOS system schema they share."""

    def __init__(self, tmp_path) -> None:
        self.schema = new_schema("eap_test_versions")
        self.tmp_path = tmp_path
        self.suffix = uuid.uuid4().hex[:8]
        self.procs: list[WorkerProcess] = []
        self.client = DBOSClient(system_database_url=DBOS_DB_URL, dbos_system_schema=self.schema)

    def start(self, name: str, version: str, current: str, **extra: str) -> WorkerProcess:
        env = _env(
            self.schema, f"{name}-{self.suffix}", EAP_APP_VERSION=version, EAP_CURRENT_APP_VERSION=current,
            EAP_WORKER_NEWER_SCHEMA="allow", **extra,
        )
        proc = WorkerProcess(env, self.tmp_path / f"{name}-{len(self.procs)}.log")
        self.procs.append(proc)
        proc.wait_ready()
        return proc

    def rows(self, sql: str, **params) -> list[tuple]:
        engine = create_engine(DBOS_DB_URL.replace("postgresql://", "postgresql+psycopg://", 1))
        try:
            with engine.connect() as conn:
                return [tuple(r) for r in conn.execute(text(sql.format(schema=f'"{self.schema}"')), params)]
        finally:
            engine.dispose()

    def workflow(self, run_id) -> tuple[str, str | None, str | None]:
        """(status, application version, executor) of the run's DBOS workflow."""
        (row,) = self.rows(
            "SELECT status, application_version, executor_id FROM {schema}.workflow_status WHERE workflow_uuid = :i",
            i=str(run_id),
        )
        return row

    def latest(self) -> str:
        return self.client.get_latest_application_version()["version_name"]

    def schedules(self) -> list[tuple]:
        return self.rows("SELECT schedule_name, schedule FROM {schema}.workflow_schedules ORDER BY 1")

    def close(self) -> None:
        for proc in self.procs:
            proc.kill()
        self.client.destroy()
        drop_schema(self.schema)


@pytest.fixture
def deployment(worker, tmp_path):
    deployment = Deployment(tmp_path)
    try:
        yield deployment
    finally:
        deployment.close()
        with worker.engine.begin() as conn:
            conn.execute(
                text("DELETE FROM worker_executors WHERE system_schema = :s"), {"s": deployment.schema}
            )


def _enqueue(worker, deployment, tenant, version: str, spec=None, prompt: str = "Laptop will not boot"):
    return enqueue_run(
        deployment.client, worker.run_store, tenant_id=tenant, spec=spec or ticket_spec(), input_text=prompt,
        app_version=version,
    )


def test_old_runs_finish_on_the_old_workers_while_new_runs_go_to_the_new_ones(worker, tenant, deployment):
    old = deployment.start("old", OLD, OLD)
    assert deployment.latest() == OLD
    waiting = _enqueue(worker, deployment, tenant, OLD, gated_spec(), PROMPT)
    call_id = _waiting_call(worker, waiting)

    new = deployment.start("new", NEW, NEW)
    assert deployment.latest() == NEW
    fresh = _enqueue(worker, deployment, tenant, NEW)
    assert wait_terminal(worker.run_store, tenant, fresh, timeout=90)["status"] == "completed"
    wait_for(lambda: deployment.workflow(fresh)[0] == "SUCCESS", what="the new run's workflow")
    assert deployment.workflow(fresh)[1:] == (NEW, f"new-{deployment.suffix}")
    # The API of the previous release, still rolling over: its run belongs to the old workers.
    straggler = _enqueue(worker, deployment, tenant, OLD)
    assert wait_terminal(worker.run_store, tenant, straggler, timeout=90)["status"] == "completed"
    assert deployment.workflow(straggler)[1:] == (OLD, f"old-{deployment.suffix}")

    # The old pod restarts after the release: it stays an old worker and leaves the schedules alone.
    schedules = deployment.schedules()
    old.stop()
    restarted = deployment.start("old", OLD, NEW, EAP_CANCEL_RECONCILE_SCHEDULE="*/7 * * * *")
    assert "is not the current one" in restarted.log_path.read_text()
    assert deployment.latest() == NEW
    assert deployment.schedules() == schedules
    assert versions.unfinished(deployment.client, OLD) >= 1

    _approve(worker, deployment.client, tenant, waiting, call_id)
    run = wait_terminal(worker.run_store, tenant, waiting, timeout=90)
    assert run["status"] == "completed", (run["error"], restarted.log_path.read_text())
    wait_for(lambda: deployment.workflow(waiting)[0] == "SUCCESS", what="the old run's workflow")
    assert deployment.workflow(waiting)[1:] == (OLD, f"old-{deployment.suffix}")
    assert [e[1] for e in event_rows(worker.engine, waiting)][-1] == "end"
    assert worker.tickets.call_count(tenant, f"{waiting}:") == 1
    # Drained: nothing of the old version is left, so its workers may be removed.
    wait_for(lambda: versions.unfinished(deployment.client, OLD) == 0, timeout=90, what="the old version to drain")
    # Scheduled workflows went to the latest version, whichever worker's clock fired them.
    assert {
        v for (v,) in deployment.rows(
            "SELECT DISTINCT application_version FROM {schema}.workflow_status WHERE schedule_name IS NOT NULL"
            " AND created_at > (SELECT created_at FROM {schema}.workflow_status WHERE workflow_uuid = :i)",
            i=str(fresh),
        )
    } <= {NEW}
    assert new.proc.poll() is None


def test_no_worker_takes_a_run_of_another_version(worker, tenant, deployment):
    deployment.start("new", NEW, NEW)
    old_run = _enqueue(worker, deployment, tenant, OLD)
    new_run = _enqueue(worker, deployment, tenant, NEW)
    assert wait_terminal(worker.run_store, tenant, new_run, timeout=90)["status"] == "completed"
    # Behind it in the queue, and still there: no old worker runs.
    assert worker.run_store.get_run(tenant, old_run)["status"] == "queued"
    assert deployment.workflow(old_run)[:2] == ("ENQUEUED", OLD)

    deployment.start("old", OLD, NEW)
    assert wait_terminal(worker.run_store, tenant, old_run, timeout=90)["status"] == "completed"
    assert deployment.workflow(old_run)[2] == f"old-{deployment.suffix}"


def test_a_dead_old_workers_run_is_taken_over_only_by_an_old_worker(worker, tenant, deployment):
    dead = deployment.start("old-a", OLD, OLD, **FAST_TAKEOVER)
    run_id = _enqueue(worker, deployment, tenant, OLD, gated_spec(), PROMPT)
    call_id = _waiting_call(worker, run_id)
    new = deployment.start("new", NEW, NEW, **FAST_TAKEOVER)
    dead.kill()

    # The new worker sweeps well past the threshold: a run of another version is not its to take.
    witness = _enqueue(worker, deployment, tenant, NEW, gated_spec(), PROMPT)
    witness_call = _waiting_call(worker, witness)

    def silent_for() -> bool:
        with worker.engine.connect() as conn:
            return conn.execute(
                text(
                    "SELECT clock_timestamp() - last_seen_at > interval '15 seconds' FROM worker_executors"
                    " WHERE system_schema = :s AND executor_id = :e"
                ),
                {"s": deployment.schema, "e": f"old-a-{deployment.suffix}"},
            ).scalar_one()

    wait_for(silent_for, timeout=60, what="the dead executor to be silent for several thresholds")
    assert "took over" not in new.log_path.read_text()
    assert deployment.workflow(run_id) == ("PENDING", OLD, f"old-a-{deployment.suffix}")

    survivor = deployment.start("old-b", OLD, NEW, **FAST_TAKEOVER)
    wait_for(
        lambda: f"took over 1 pending workflow(s) of executor old-a-{deployment.suffix}" in survivor.log_path.read_text(),
        timeout=90, what="the takeover by a worker of the same version",
    )
    _approve(worker, deployment.client, tenant, run_id, call_id)
    assert wait_terminal(worker.run_store, tenant, run_id, timeout=90)["status"] == "completed"
    assert deployment.workflow(run_id)[2] == f"old-b-{deployment.suffix}"
    _approve(worker, deployment.client, tenant, witness, witness_call)
    assert wait_terminal(worker.run_store, tenant, witness, timeout=90)["status"] == "completed"


def test_the_versions_command_lists_and_promotes(worker, tenant, deployment, monkeypatch, capsys):
    deployment.start("old", OLD, OLD).stop()
    deployment.start("new", NEW, NEW)
    monkeypatch.setenv("EAP_DBOS_URL", DBOS_DB_URL)
    monkeypatch.setenv("EAP_DBOS_SYSTEM_SCHEMA", deployment.schema)
    queued = _enqueue(worker, deployment, tenant, OLD)

    assert versions.main(["list"]) == 0
    listed = capsys.readouterr().out.splitlines()
    assert listed[0].startswith(f"{NEW} unfinished=") and f"{OLD} unfinished=1" in listed
    # A deploy that fails back to the previous version.
    assert versions.main(["promote", OLD]) == 0
    assert deployment.latest() == OLD
    assert versions.main(["promote", "v-never000000"]) == 1
    assert "no application version v-never000000" in capsys.readouterr().err
    assert deployment.workflow(queued)[0] == "ENQUEUED"


@pytest.mark.parametrize(
    ("current", "newer", "is_current", "allowed"),
    [(None, None, True, False), (OLD, "allow", True, True), (NEW, "refuse", False, False), (" ", "", True, False)],
)
def test_a_workers_settings_say_whether_it_is_current(monkeypatch, current, newer, is_current, allowed):
    monkeypatch.setenv("EAP_APP_VERSION", OLD)
    for name, value in (("EAP_CURRENT_APP_VERSION", current), ("EAP_WORKER_NEWER_SCHEMA", newer)):
        monkeypatch.delenv(name, raising=False) if value is None else monkeypatch.setenv(name, value)
    settings = WorkerSettings.from_env()
    assert (settings.is_current, settings.allow_newer_schema) == (is_current, allowed)


def test_an_unknown_newer_schema_setting_stops_the_start(monkeypatch):
    monkeypatch.setenv("EAP_WORKER_NEWER_SCHEMA", "yes")
    with pytest.raises(ValueError, match="EAP_WORKER_NEWER_SCHEMA must be 'allow' or 'refuse'"):
        WorkerSettings.from_env()
