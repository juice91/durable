"""The quiesce of a restored database (eap_run_store.restore_quiesce): nothing that was under way at the backup point
goes on by itself, and nothing starts again until an operator releases the platform."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from eap_run_store.knowledge import KnowledgeStore
from eap_run_store import (
    AgentMessageStore,
    EventLog,
    PostgresSideEffectStore,
    RestoreQuiesceStore,
    RunStore,
    RunSubscriptionStore,
    ScheduleStore,
)

LATER = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def quiesce(engine, test_tenant):
    yield RestoreQuiesceStore(engine)
    # An active row would make every later API of this session read-only.
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM restore_quiesce"))


def _run(engine, tenant: str, status: str = "running") -> str:
    run_id = uuid.uuid4()
    store = RunStore(engine)
    store.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", run_id)
    if status == "running":
        store.mark_running(tenant, run_id)
    return str(run_id)


def _events(engine, tenant: str, run_id: str) -> list[tuple[str, dict]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT event_key, data FROM execution_events WHERE tenant_id = :t AND run_id = :r ORDER BY seq"),
            {"t": tenant, "r": run_id},
        ).all()
    return [(r.event_key, r.data) for r in rows]


def _quiesce(store: RestoreQuiesceStore, tenant: str) -> dict:
    quiesce_id = store.begin()
    store.quiesce_data(quiesce_id, tenant_id=tenant)
    return store.active()["report"]


def test_nothing_is_active_until_a_quiesce_begins_and_begin_is_idempotent(quiesce):
    assert quiesce.active() is None
    first = quiesce.begin()
    assert quiesce.begin() == first
    assert quiesce.active()["id"] == first


def test_unfinished_runs_need_attention_and_finished_ones_are_left_alone(engine, test_tenant, quiesce):
    queued = _run(engine, test_tenant, "queued")
    running = _run(engine, test_tenant)
    done = _run(engine, test_tenant)
    RunStore(engine).finish_with_end(test_tenant, uuid.UUID(done), "completed", output="ok")
    PostgresSideEffectStore(engine, test_tenant).reserve(f"{running}:post:1")
    before = _events(engine, test_tenant, done)

    report = _quiesce(quiesce, test_tenant)

    flagged = {r["run_id"]: r for r in report["runs_flagged"]}
    assert set(flagged) == {queued, running}
    assert flagged[queued]["previous_status"] == "queued"
    # The side effect whose outcome nobody knows is named, so the operator can check the outside world.
    assert flagged[running]["reserved_side_effects"] == [f"{running}:post:1"]
    for run_id in (queued, running):
        row = RunStore(engine).get_run(test_tenant, uuid.UUID(run_id))
        assert row["status"] == "needs_attention"
        end = dict(_events(engine, test_tenant, run_id))["end"]
        assert (end["status"], end["error_code"]) == ("needs_attention", "restore_quiesced")
    assert RunStore(engine).get_run(test_tenant, uuid.UUID(done))["status"] == "completed"
    assert _events(engine, test_tenant, done) == before


def test_a_run_that_had_ended_but_not_been_marked_keeps_its_outcome(engine, test_tenant, quiesce):
    run_id = _run(engine, test_tenant)
    EventLog(engine).append(test_tenant, uuid.UUID(run_id), "end", "run_completed", {"output": "done"})

    report = _quiesce(quiesce, test_tenant)

    assert report["runs_flagged"] == []
    assert RunStore(engine).get_run(test_tenant, uuid.UUID(run_id))["status"] == "completed"


def test_open_approvals_are_closed(engine, test_tenant, quiesce):
    run_id = _run(engine, test_tenant)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO pending_approvals (tenant_id, run_id, kind, approval_key, root_run_id, deadline)"
                " VALUES (:t, :r, 'step', 'gate', :r, now() + interval '1 day')"
            ),
            {"t": test_tenant, "r": run_id},
        )

    _quiesce(quiesce, test_tenant)

    with engine.connect() as conn:
        undecided = conn.execute(
            text("SELECT count(*) FROM pending_approvals WHERE tenant_id = :t AND decided_at IS NULL"),
            {"t": test_tenant},
        ).scalar_one()
    assert undecided == 0


def _schedule(engine, tenant: str, name: str, active: bool = True) -> str:
    store = ScheduleStore(engine)
    row = store.create(
        tenant, str(uuid.uuid4()), name=name, cron="0 8 * * *", input={},
        next_fire_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    if not active:
        store.update(tenant, row["id"], active=False)
    return row["id"]


def test_due_schedules_are_paused_and_release_never_fires_the_missed_window(engine, test_tenant, quiesce):
    due = _schedule(engine, test_tenant, "due")
    paused_by_a_person = _schedule(engine, test_tenant, "off", active=False)
    store = ScheduleStore(engine)

    report = _quiesce(quiesce, test_tenant)

    assert [s["schedule_id"] for s in report["schedules_paused"]] == [due]
    assert store.get(test_tenant, due)["active"] is False
    assert store.get(test_tenant, due)["last_error"] == "restore_quiesced"
    assert [s for s in store.claim_due(LATER) if s["tenant_id"] == test_tenant] == []

    released = quiesce.release(lambda cron, zone, now: LATER)

    assert quiesce.active() is None
    assert released["schedules_resumed"] == [due]
    resumed = store.get(test_tenant, due)
    assert (resumed["active"], resumed["last_error"]) == (True, None)
    assert resumed["next_fire_at"] == LATER
    assert store.get(test_tenant, paused_by_a_person)["active"] is False


def test_release_can_leave_the_schedules_paused(engine, test_tenant, quiesce):
    due = _schedule(engine, test_tenant, "due")
    _quiesce(quiesce, test_tenant)

    released = quiesce.release(lambda cron, zone, now: LATER, resume_schedules=False)

    assert released["schedules_resumed"] == []
    assert ScheduleStore(engine).get(test_tenant, due)["active"] is False
    assert quiesce.active() is None


def test_subscriptions_wake_nobody_for_what_ended_before_the_release(engine, test_tenant, quiesce):
    subscriptions = RunSubscriptionStore(engine)
    workflow_id, conversation_id = uuid.uuid4(), uuid.uuid4()
    subscription = subscriptions.create(
        test_tenant, conversation_id=str(conversation_id), agent_id=str(uuid.uuid4()),
        workflow_id=str(workflow_id), schedule_id=None, on=["completed", "failed"], enabled=True,
        created_by="s", creator_kind="service", creator_subject="s", creator_key_id=None,
    )
    run_id = uuid.uuid4()
    RunStore(engine).create_workflow_run(test_tenant, workflow_id, 1, "{}", run_id)

    report = _quiesce(quiesce, test_tenant)

    assert [s["subscription_id"] for s in report["subscriptions_paused"]] == [subscription["id"]]
    assert subscriptions.get(test_tenant, subscription["id"])["enabled"] is False
    quiesce.release(lambda cron, zone, now: LATER)
    assert subscriptions.get(test_tenant, subscription["id"])["enabled"] is True
    found = subscriptions.discover(horizon=timedelta(days=1), max_depth=3, limit=10, tenant_id=test_tenant)
    assert found == {"pending": 0, "skipped": 0}


def test_a_second_pass_changes_nothing_and_keeps_the_report(engine, test_tenant, quiesce):
    running = _run(engine, test_tenant)
    due = _schedule(engine, test_tenant, "due")
    first = _quiesce(quiesce, test_tenant)

    second = _quiesce(quiesce, test_tenant)

    assert second == first
    assert [r["run_id"] for r in second["runs_flagged"]] == [running]
    assert [s["schedule_id"] for s in second["schedules_paused"]] == [due]


def test_cancelled_workflows_are_recorded_once(quiesce):
    quiesce_id = quiesce.begin()
    item = {"workflow_id": "w1", "name": "eap.workflow_run", "status": "PENDING"}
    quiesce.record_workflows(quiesce_id, [item])
    quiesce.record_workflows(quiesce_id, [item, {**item, "workflow_id": "w2"}])
    assert [w["workflow_id"] for w in quiesce.active()["report"]["workflows_cancelled"]] == ["w1", "w2"]


def test_release_without_a_quiesce_does_nothing(quiesce):
    assert quiesce.release(lambda cron, zone, now: LATER) is None


def test_undelivered_agent_messages_are_dropped(engine, test_tenant, quiesce):
    runs, messages = RunStore(engine), AgentMessageStore(engine)
    parent, child, agent = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    runs.create_run(test_tenant, uuid.uuid4(), 1, "lead", parent)
    runs.mark_running(test_tenant, parent)
    runs.create_child_agent_run(test_tenant, agent, 1, "help", child, parent, "ask")
    messages.link_child(test_tenant, str(parent), str(child), str(agent))
    sent = messages.send(
        test_tenant, sender_run_id=str(parent), tool_call_id="c1", child_run_id=str(child), body="go on"
    )
    assert sent["ok"] is True

    report = _quiesce(quiesce, test_tenant)

    assert [m["message_id"] for m in report["messages_dropped"]] == [sent["message_id"]]
    assert messages.claim(test_tenant, str(child), 1) == []
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT state, reason FROM agent_messages WHERE tenant_id = :t"), {"t": test_tenant}
        ).one()
    assert (row.state, row.reason) == ("undeliverable", "restore_quiesced")


@pytest.fixture
def knowledge(engine, test_tenant):
    store = KnowledgeStore(engine)
    yield store
    with engine.begin() as conn:
        for table in ("kb_documents", "knowledge_bases"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": test_tenant})  # noqa: S608


def test_a_flagged_ingest_does_not_leave_its_document_or_reindex_in_progress(engine, test_tenant, quiesce, knowledge):
    # The stranded-runs sweep never looks at a finished run, so what the quiesce does not close stays open for ever.
    kb_id = knowledge.create_knowledge_base(test_tenant, name="kb", embedding_model="test:hash", dimensions=1536)["id"]
    ingest, reindex = uuid.uuid4(), uuid.uuid4()
    put = knowledge.put_document(
        test_tenant, kb_id, document_key="handbook", title="Handbook", content="# Handbook\n",
        mime_type="text/markdown", metadata={}, run_id=str(ingest),
    )
    document_id, version = put.document["id"], put.document["latest_version"]
    runs = RunStore(engine)
    runs.create_kb_ingest_run(
        test_tenant, kb_id, json.dumps({"doc_version": version, "document_id": document_id}), ingest
    )
    pending = knowledge.start_reindex(
        test_tenant, kb_id, embedding_model="test:hash", dimensions=1536
    )["pending_generation"]
    runs.create_kb_ingest_run(test_tenant, kb_id, json.dumps({"reindex": pending}), reindex)

    report = _quiesce(quiesce, test_tenant)

    assert {r["run_id"] for r in report["runs_flagged"]} == {str(ingest), str(reindex)}
    document = knowledge.get_document_by_id(test_tenant, document_id)
    assert document["status"] == "failed" and document["error"].startswith("restore_quiesced:")
    kb = knowledge.get_knowledge_base(test_tenant, kb_id)
    assert kb["status"] == "reindex_failed" and kb["error"].startswith("restore_quiesced:")


def test_the_stranded_runs_sweep_leaves_flagged_runs_alone_after_the_release(engine, test_tenant, quiesce):
    flagged = _run(engine, test_tenant)
    _quiesce(quiesce, test_tenant)
    quiesce.release(lambda cron, zone, now: LATER)
    before = (RunStore(engine).get_run(test_tenant, uuid.UUID(flagged)), _events(engine, test_tenant, flagged))

    store = RunStore(engine)
    found = store.find_stranded_candidates(timedelta(0), 10_000)
    written = store.finish_stranded(test_tenant, flagged, quiet_for=timedelta(0), reason="CANCELLED")

    assert flagged not in {r["run_id"] for r in found}
    assert written is None
    assert (store.get_run(test_tenant, uuid.UUID(flagged)), _events(engine, test_tenant, flagged)) == before
