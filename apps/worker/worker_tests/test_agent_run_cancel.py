"""Stop on a chat turn whose model never answers, with the real worker, DBOS and the API's cancel service: the DBOS
workflow is cancelled, the run ends once, and the conversation takes the next turn. A cancel the API did not finish
is finished by the reconciler."""

from __future__ import annotations

import uuid

from dbos import DBOS
from sqlalchemy.orm import Session

from eap_api.launcher import DBOSRunLauncher, LauncherSettings
from eap_api.services.run_cancel import RunCancelService
from eap_run_store import EventLog
from eap_worker.cancel_reconcile import ReconcileConfig, apply_cancel_reconcile_schedule, CANCEL_RECONCILE_SCHEDULE_NAME
from worker_tests.conftest import event_rows, ticket_spec, wait_for, wait_terminal
from worker_tests.test_conversation import start_turn, step_names

HANG = ticket_spec(tools=(), model="hang")


def hung_turn(worker, client, tenant: str) -> tuple[str, uuid.UUID]:
    conversation, _ = worker.run_store.create_conversation(tenant, uuid.uuid4())
    run_id = start_turn(client, worker.run_store, tenant, conversation["id"], "hello", spec=HANG)
    # The model request is in flight: its step is recorded only when it ends, so wait for the one before it.
    wait_for(lambda: any("get_tools" in n for n in step_names(worker.settings.dbos_system_schema, run_id)), 60,
             what="the turn to reach its model request")
    return conversation["id"], run_id


def service(worker, client, session: Session) -> RunCancelService:
    settings = LauncherSettings("postgresql://unused/x", worker.settings.dbos_system_schema, "m1-test")
    return RunCancelService(session, worker.run_store, EventLog(worker.engine), DBOSRunLauncher(settings, client=client))


def test_stop_ends_a_hung_turn_and_the_conversation_goes_on(worker, client, tenant):
    conversation, run_id = hung_turn(worker, client, tenant)
    with Session(worker.engine) as session:
        answer = service(worker, client, session).cancel(tenant, "user-1", run_id)
    assert (answer["kind"], answer["status"], answer["cancelled"]) == ("agent", "failed", True)
    assert client.retrieve_workflow(str(run_id)).get_status().status == "CANCELLED"
    assert [e[1] for e in event_rows(worker.engine, run_id) if e[1] in ("cancel", "end")] == ["cancel", "end"]
    answered = start_turn(client, worker.run_store, tenant, conversation, "again",
                          spec=ticket_spec(tools=(), model="history"))
    row = wait_terminal(worker.run_store, tenant, answered)
    assert row["status"] == "completed", row["error"]
    assert "hello" not in row["output"]  # a stopped turn is not part of the history


def test_the_reconciler_finishes_a_turn_cancel_the_api_did_not(worker, client, tenant):
    _, run_id = hung_turn(worker, client, tenant)
    EventLog(worker.engine).append(tenant, run_id, "cancel", "cancel_requested", {"requested_by": "user-1"})
    try:
        apply_cancel_reconcile_schedule(ReconcileConfig(schedule="*/2 * * * * *", after_seconds=1, limit=1000))
        row = wait_terminal(worker.run_store, tenant, run_id)
    finally:
        DBOS.delete_schedule(CANCEL_RECONCILE_SCHEDULE_NAME)
    assert row["status"] == "failed"
    assert client.retrieve_workflow(str(run_id)).get_status().status == "CANCELLED"
