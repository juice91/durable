"""The scheduled `eap.stranded_runs`: a run whose DBOS workflow is gone is finished once; a live one never.

Ages are made by moving the run's (and its workflow's) timestamps back; the sweep runs with the default graces, so
no other test's run is old enough to be touched.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from dbos import DBOS
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from eap_run_store import RUN_STRANDED_ERROR
from eap_run_store.kb_sources import ConnectionStore, SourceStore, SyncStore
from eap_run_store.knowledge import KnowledgeStore
from eap_schemas.run_queue import run_queue_target
from eap_schemas.settings import SettingError

# Imported at collection, so the workflow is registered before the session worker launches DBOS.
from eap_worker.stranded_runs import (
    STRANDED_SCHEDULE_NAME,
    StrandedRunsConfig,
    StrandedRunsConfigError,
    apply_stranded_runs_schedule,
    finish_stranded_step,
    stranded_runs,
)
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, wait_for, wait_terminal
from worker_tests.kb_ingest_helpers import cleanup_knowledge, create_kb, ingest_input, markdown_doc, upload
from worker_tests.test_tool_approval import decide, gated_spec, prompt, wait_waiting
from worker_tests.workflow_run_helpers import agent_spec, cleanup_definitions, publish_workflow

CONTEXT = {"grace_seconds": 300, "missing_grace_seconds": 900, "limit": 1000}


@pytest.fixture
def dbos_engine(worker_settings):
    engine = create_engine(worker_settings.dbos_system_database_url.replace("postgresql://", "postgresql+psycopg://", 1))
    yield engine
    engine.dispose()


@pytest.fixture
def age(worker, worker_settings, dbos_engine):
    """Make a run, and its DBOS workflow if it has one, look quiet for `seconds`."""

    def move(run_id, seconds: int = 3600) -> None:
        with worker.engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE runs SET updated_at = now() - make_interval(secs => :s),"
                    " heartbeat_at = heartbeat_at - make_interval(secs => :s) WHERE id = :r"
                ),
                {"s": seconds, "r": str(run_id)},
            )
        with dbos_engine.begin() as conn:
            conn.execute(
                text(f'UPDATE "{worker_settings.dbos_system_schema}".workflow_status'
                     " SET updated_at = updated_at - :ms WHERE workflow_uuid = :r"),
                {"ms": seconds * 1000, "r": str(run_id)},
            )

    return move


def sweep() -> dict[str, int]:
    return DBOS.start_workflow(stranded_runs, datetime.now(timezone.utc), CONTEXT).get_result()


def audits(worker, run_id) -> list[dict]:
    with worker.engine.connect() as conn:
        return [
            dict(r._mapping) for r in conn.execute(
                text("SELECT actor_subject, action, outcome, detail FROM audit_log WHERE run_id = :r"),
                {"r": str(run_id)},
            )
        ]


def ends(worker, run_id) -> list[tuple]:
    return [e for e in event_rows(worker.engine, run_id) if e[1] == "end"]


def wait_status(client, run_id, status: str) -> None:
    wait_for(lambda: client.retrieve_workflow(str(run_id)).get_status().status == status, timeout=60,
             what=f"workflow {run_id} to be {status}")


def enqueue_unserved(client, tenant, run_id) -> None:
    """A workflow no worker takes: it stays ENQUEUED."""
    client.enqueue(
        {**run_queue_target(tenant), "workflow_name": "eap.workflow_run", "workflow_id": str(run_id),
         "app_version": "never-served"},
        str(run_id), tenant, str(uuid.uuid4()), "{}",
    )


def permanent() -> OperationalError:
    return OperationalError("UPDATE runs", {}, psycopg.errors.DiskFull("could not extend file"))


# --------------------------------------------------------------------------- configuration


def test_config_defaults_env_off_and_bad_values():
    assert StrandedRunsConfig.from_env({}) == StrandedRunsConfig("30 * * * * *", 300, 900, 100, False)
    given = StrandedRunsConfig.from_env({
        "EAP_STRANDED_RUNS_SCHEDULE": "*/5 * * * * *", "EAP_STRANDED_RUNS_GRACE_SECONDS": "7",
        "EAP_STRANDED_RUNS_MISSING_GRACE_SECONDS": "9", "EAP_STRANDED_RUNS_LIMIT": "3",
    })
    assert given.to_context() == {
        "grace_seconds": 7, "missing_grace_seconds": 9, "limit": 3,
        "handoff_grace_seconds": 60, "handoff_attempts": 3, "handoff_limit": 20,
    }
    handoff = StrandedRunsConfig.from_env({
        "EAP_STRANDED_RUNS_HANDOFF_GRACE_SECONDS": "15", "EAP_STRANDED_RUNS_HANDOFF_ATTEMPTS": "0",
        "EAP_STRANDED_RUNS_HANDOFF_LIMIT": "2",
    })
    assert (handoff.handoff_grace_seconds, handoff.handoff_attempts, handoff.handoff_limit) == (15, 0, 2)
    assert StrandedRunsConfig.from_context(handoff.to_context()) == handoff  # 0 attempts survives the context
    with pytest.raises(SettingError):
        StrandedRunsConfig.from_env({"EAP_STRANDED_RUNS_HANDOFF_GRACE_SECONDS": "5"})
    assert StrandedRunsConfig.from_env({"EAP_STRANDED_RUNS_SCHEDULE": "OFF"}).off
    with pytest.raises(StrandedRunsConfigError):
        StrandedRunsConfig.from_env({"EAP_STRANDED_RUNS_SCHEDULE": "often"})
    with pytest.raises(SettingError):
        StrandedRunsConfig.from_env({"EAP_STRANDED_RUNS_GRACE_SECONDS": "0"})
    assert StrandedRunsConfig.from_context({"grace_seconds": -1, "limit": "x"}) == StrandedRunsConfig()
    assert StrandedRunsConfig.from_context(None) == StrandedRunsConfig()


def test_schedule_is_applied_and_removed(worker):
    try:
        assert apply_stranded_runs_schedule(StrandedRunsConfig(grace_seconds=60)) == "applied"
        assert DBOS.get_schedule(STRANDED_SCHEDULE_NAME)["context"]["grace_seconds"] == 60
        assert apply_stranded_runs_schedule(StrandedRunsConfig(off=True)) == "removed"
        assert DBOS.get_schedule(STRANDED_SCHEDULE_NAME) is None
    finally:
        DBOS.delete_schedule(STRANDED_SCHEDULE_NAME)


# --------------------------------------------------------------------------- ended workflows


def test_a_turn_whose_workflow_ended_error_is_finished_once_and_unblocks_the_conversation(
    worker, client, tenant, age, monkeypatch
):
    """The end event cannot be written: the workflow raises, DBOS records ERROR and never recovers it."""
    real = worker.event_log.append

    def append(tenant_id, run_id, key, *args, **kwargs):
        if tenant_id == tenant and key == "end":
            raise permanent()
        return real(tenant_id, run_id, key, *args, **kwargs)

    monkeypatch.setattr(worker.event_log, "append", append)
    conversation, _ = worker.run_store.create_conversation(tenant, uuid.uuid4())
    run_id, _ = worker.run_store.create_turn(tenant, conversation["id"], 1, "hi", uuid.uuid4())
    enqueue_run(client, worker.run_store, tenant_id=tenant, spec=agent_spec(), input_text="hi",
                app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(conversation["agent_id"]), create_row=False)
    wait_status(client, run_id, "ERROR")
    assert worker.run_store.get_run(tenant, run_id)["status"] == "running"

    sweep()
    assert worker.run_store.get_run(tenant, run_id)["status"] == "running"  # inside the grace
    age(run_id)
    assert sweep()["finished"] >= 1
    sweep()

    run = worker.run_store.get_run(tenant, run_id)
    assert (run["status"], run["error"]) == ("failed", RUN_STRANDED_ERROR)
    assert [e[3]["error_code"] for e in ends(worker, run_id)] == ["run_stranded"]
    assert audits(worker, run_id) == [{
        "actor_subject": "system:stranded-runs", "action": "run.reconcile", "outcome": "success",
        "detail": {"status": "failed", "reason": "ERROR"},
    }]
    worker.run_store.create_turn(tenant, conversation["id"], 1, "again", uuid.uuid4())  # no TurnInProgress


def test_a_lost_finish_takes_the_status_of_the_end_event(worker, client, tenant, age, monkeypatch):
    real = worker.run_store.set_status

    def set_status(tenant_id, *args, **kwargs):
        if tenant_id == tenant:
            raise permanent()
        return real(tenant_id, *args, **kwargs)

    monkeypatch.setattr(worker.run_store, "set_status", set_status)
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=agent_spec(), input_text="hi",
                         app_version=APP_VERSION)
    wait_status(client, run_id, "ERROR")
    age(run_id)
    sweep()
    run = worker.run_store.get_run(tenant, run_id)
    assert (run["status"], run["output"], run["error"]) == ("completed", "Echo: hi", None)
    assert len(ends(worker, run_id)) == 1 and audits(worker, run_id)[0]["detail"]["status"] == "completed"


@pytest.mark.parametrize("workflow_status", ["CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"])
def test_other_dead_workflows_and_an_unknown_side_effect(
    worker, worker_settings, client, tenant, age, dbos_engine, workflow_status
):
    run_id = uuid.uuid4()
    worker.run_store.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", run_id)
    enqueue_unserved(client, tenant, run_id)
    with dbos_engine.begin() as conn:
        conn.execute(
            text(f'UPDATE "{worker_settings.dbos_system_schema}".workflow_status SET status = :s'
                 " WHERE workflow_uuid = :r"),
            {"s": workflow_status, "r": str(run_id)},
        )
    with worker.engine.begin() as conn:
        conn.execute(
            text("INSERT INTO side_effects (tenant_id, key, state, created_at) VALUES (:t, :k, 'reserved', now())"),
            {"t": tenant, "k": f"{run_id}:post"},
        )
    age(run_id)
    sweep()
    assert worker.run_store.get_run(tenant, run_id)["status"] == "needs_attention"
    assert audits(worker, run_id)[0]["detail"] == {"status": "needs_attention", "reason": workflow_status}


# --------------------------------------------------------------------------- live runs


def test_a_live_run_is_never_touched(worker, client, tenant, age):
    """Parked on an approval (PENDING) and queued behind nobody (ENQUEUED), however long they have been quiet."""
    waiting = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=gated_spec(), input_text=prompt(),
                          app_version=APP_VERSION)
    call_id = wait_waiting(worker, waiting)[0]["tool_call_id"]
    queued = uuid.uuid4()
    worker.run_store.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", queued)
    enqueue_unserved(client, tenant, queued)
    age(waiting, 30 * 86400)
    age(queued, 30 * 86400)

    sweep()
    # Asked directly, as when a workflow came back between `find` and `finish`.
    for run_id in (waiting, queued):
        assert DBOS.start_workflow(_finish_once, tenant, str(run_id)).get_result() is None
    for run_id in (waiting, queued):
        assert not ends(worker, run_id) and not audits(worker, run_id)
    assert worker.run_store.get_run(tenant, queued)["status"] == "queued"

    assert decide(worker, client, tenant, waiting, call_id) == "created"
    assert wait_terminal(worker.run_store, tenant, waiting)["status"] == "completed"


@DBOS.workflow(name="test.finish_stranded_once")
def _finish_once(tenant_id: str, run_id: str) -> str | None:
    return finish_stranded_step(tenant_id, run_id, 300)


# --------------------------------------------------------------------------- absent workflows


def test_a_run_without_a_workflow_is_finished_after_the_longer_grace(worker, tenant, age):
    old, young, parent, child = (uuid.uuid4() for _ in range(4))
    for run_id in (old, young, parent):
        worker.run_store.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", run_id)
    worker.run_store.create_child_agent_run(tenant, uuid.uuid4(), 1, "hi", child, parent, "ask")
    age(old)
    age(young, 600)  # past the grace of an ended workflow, not of a missing one
    age(child)  # its parent is unfinished and may still start it

    sweep()
    assert worker.run_store.get_run(tenant, old)["status"] == "failed"
    assert audits(worker, old)[0]["detail"] == {"status": "failed", "reason": "ABSENT"}
    for run_id in (young, parent, child):
        assert worker.run_store.get_run(tenant, run_id)["status"] == "queued", run_id

    age(parent)
    sweep()  # the parent
    age(child)
    sweep()  # then its child
    assert [worker.run_store.get_run(tenant, r)["status"] for r in (parent, child)] == ["failed", "failed"]


def test_a_scheduled_run_the_tick_still_starts_is_left_to_it(worker, tenant, age):
    spec = {"name": "w", "input_schema": {"type": "object"}, "start": "t",
            "steps": [{"id": "t", "type": "tool", "tool_id": "clock.now", "input": {}}]}
    workflow_id, _ = publish_workflow(worker.engine, tenant, spec)
    run_id = uuid.uuid4()
    try:
        worker.run_store.create_workflow_run(tenant, workflow_id, 1, "{}", run_id, schedule_id=uuid.uuid4())
        with worker.engine.begin() as conn:  # fired an hour ago: inside the tick's orphan window
            conn.execute(text("UPDATE runs SET created_at = now() - interval '1 hour' WHERE id = :r"),
                         {"r": str(run_id)})
        age(run_id)
        sweep()
        assert worker.run_store.get_run(tenant, run_id)["status"] == "queued"
    finally:
        cleanup_definitions(worker.engine, tenant)


# --------------------------------------------------------------------------- knowledge work


@pytest.fixture
def knowledge(worker, tenant):
    yield KnowledgeStore(worker.engine)
    cleanup_knowledge(worker.engine, tenant)
    with worker.engine.begin() as conn:
        conn.execute(text("DELETE FROM settings_connections WHERE tenant_id = :t"), {"t": tenant})


def test_a_stranded_ingest_marks_its_document_failed(worker, tenant, age, knowledge):
    kb_id = create_kb(knowledge, tenant)
    document_id, version, run_id = upload(knowledge, tenant, kb_id, markdown_doc(2))
    worker.run_store.create_kb_ingest_run(tenant, kb_id, ingest_input(document_id, version), run_id)
    age(run_id)
    sweep()
    document = knowledge.get_document_by_id(tenant, document_id)
    assert document["status"] == "failed" and document["error"].startswith("run_stranded: ")
    assert worker.run_store.get_run(tenant, run_id)["status"] == "failed"


def test_a_stranded_sync_run_closes_its_sync_row(worker, tenant, age, knowledge):
    kb_id = create_kb(knowledge, tenant)
    connection = ConnectionStore(worker.engine).create(
        tenant, name="c", kind="oauth2_client_credentials", base_url=None, config={}, credential_refs={}, service="custom"
    )
    source = SourceStore(worker.engine).create(
        tenant, knowledge_base_id=kb_id, connection_id=connection.id, name="s", kind="product_catalog",
        provider="fake",
    )
    run_id = uuid.uuid4()
    worker.run_store.create_kb_source_sync_run(tenant, run_id, source.id, {"mode": "full"})
    syncs = SyncStore(worker.engine)
    syncs.create(tenant, str(uuid.uuid4()), source.id, str(run_id), "full", "hash")
    age(run_id)
    sweep()
    assert syncs.get_by_run(tenant, str(run_id)).status == "failed"
    assert worker.run_store.get_run(tenant, run_id)["status"] == "failed"
