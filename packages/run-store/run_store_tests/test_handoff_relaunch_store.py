"""HandoffStore: which recorded runs the sweep may launch, and the claim that records one attempt."""

from __future__ import annotations

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text

from eap_db.testing import delete_tenant_rows
from eap_run_store import CANCEL_EVENT_KEY
from eap_run_store.handoff_relaunch import DRAFT_HANDOFF_VERSION, RELAUNCH_AUDIT_ACTION, HandoffStore
from eap_schemas.run_options import RunOptions

GRACE, UNTIL = timedelta(seconds=60), timedelta(seconds=900)
SPEC = {"spec_version": 1, "name": "A", "instructions": "x", "model": {"provider": "test", "name": "echo"}}


@pytest.fixture
def tenant(engine):
    tenant_id = f"test_tenant_{uuid4().hex[:8]}"
    yield tenant_id
    with engine.begin() as conn:
        delete_tenant_rows(conn, tenant_id, "audit_log", "execution_events", "side_effects")
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"), {"t": tenant_id})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant_id})


@pytest.fixture
def store(engine):
    return HandoffStore(engine)


def age(engine, run_id, seconds: int = 120) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE runs SET updated_at = now() - make_interval(secs => :s) WHERE id = :r"),
            {"s": seconds, "r": str(run_id)},
        )


def listed(store, tenant, attempts: int = 3) -> set[str]:
    return {r["run_id"] for r in store.find_unhanded(GRACE, UNTIL, attempts, 100) if r["tenant_id"] == tenant}


def claim(store, tenant, run_id, attempts: int = 3):
    return store.claim_relaunch(tenant, str(run_id), grace=GRACE, until=UNTIL, max_attempts=attempts)


def test_the_kinds_an_api_request_hands_off_are_candidates_with_what_their_hand_off_needs(run_store, store, engine, tenant):
    draft, tool, eval_run, ingest = (uuid4() for _ in range(4))
    kb = uuid4()
    run_store.create_run(tenant, uuid4(), None, "hi", draft, traceparent="00-aa-bb-01", options=RunOptions(draft_spec=SPEC))
    run_store.create_tool_run(tenant, "clock.now", "{}", tool)
    with engine.begin() as conn:  # the snapshot is validated by create_eval_run; the hand-off carries it as it is
        conn.execute(
            text(
                "INSERT INTO runs (id, tenant_id, kind, agent_id, draft_spec, eval_suite_id, status, input, created_at,"
                " updated_at) VALUES (:r, :t, 'eval', :a, CAST(:s AS JSONB), :suite, 'queued', :i, now(), now())"
            ),
            {"r": str(eval_run), "t": tenant, "a": str(uuid4()), "s": json.dumps(SPEC), "suite": str(uuid4()),
             "i": '{"cases":[]}'},
        )
    run_store.create_kb_ingest_run(tenant, kb, '{"reindex":1}', ingest)
    for run_id in (draft, tool, eval_run, ingest):
        age(engine, run_id)

    assert listed(store, tenant) == {str(r) for r in (draft, tool, eval_run, ingest)}
    got = {run_id: claim(store, tenant, run_id) for run_id in (draft, tool, eval_run, ingest)}
    assert got[draft]["kind"] == "agent" and got[draft]["version"] == DRAFT_HANDOFF_VERSION
    assert json.loads(got[draft]["spec_json"]) == SPEC and got[draft]["traceparent"] == "00-aa-bb-01"
    assert (got[tool]["tool_id"], got[tool]["input"]) == ("clock.now", "{}")
    assert got[eval_run]["kind"] == "eval" and got[eval_run]["input"] == '{"cases":[]}'
    assert (got[ingest]["knowledge_base_id"], got[ingest]["input"]) == (str(kb), '{"reindex":1}')


def test_only_a_quiet_queued_run_inside_the_window_is_a_candidate(run_store, event_log, store, engine, tenant):
    inside, young, old, running, done, cancelled, scheduled = (uuid4() for _ in range(7))
    for run_id in (inside, young, old, running, done, cancelled, scheduled):
        run_store.create_tool_run(tenant, "clock.now", "{}", run_id)
        age(engine, run_id)
    age(engine, young, 30)  # inside the grace
    age(engine, old, 1000)  # past the window: the stranded sweep closes it
    run_store.mark_running(tenant, running)
    age(engine, running)
    run_store.finish_with_end(tenant, done, "completed", "ok")
    event_log.append(tenant, cancelled, CANCEL_EVENT_KEY, "cancel_requested", {"requested_by": "ada"})
    with engine.begin() as conn:
        conn.execute(text("UPDATE runs SET schedule_id = :s WHERE id = :r"), {"s": str(uuid4()), "r": str(scheduled)})

    assert listed(store, tenant) == {str(inside)}
    for run_id in (young, old, running, done, cancelled, scheduled):
        assert claim(store, tenant, run_id) is None, run_id


def test_a_child_run_and_a_run_whose_definition_is_gone_are_not_candidates(run_store, store, engine, tenant):
    parent, child, orphan, workflow = uuid4(), uuid4(), uuid4(), uuid4()
    run_store.create_workflow_run(tenant, uuid4(), 1, "{}", parent)  # no such published version
    run_store.create_child_agent_run(tenant, uuid4(), 1, "hi", child, parent, "ask")
    run_store.create_run(tenant, uuid4(), 1, "hi", orphan)  # agent version 1 of an agent that has none
    for run_id in (parent, child, orphan):
        age(engine, run_id)
    assert listed(store, tenant) == set()
    assert claim(store, tenant, child) is None and claim(store, tenant, orphan) is None and claim(store, tenant, workflow) is None


def test_a_claim_is_audited_and_counted_and_a_second_one_waits_for_the_grace(run_store, store, engine, tenant):
    run_id = uuid4()
    run_store.create_tool_run(tenant, "clock.now", "{}", run_id)
    age(engine, run_id)

    first = claim(store, tenant, run_id)
    assert first is not None and first["attempt"] == 1
    assert claim(store, tenant, run_id) is None  # the claim just made is younger than the grace
    assert listed(store, tenant) == {str(run_id)}  # still a candidate: the sweep asks DBOS before it claims
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT actor_subject, outcome, detail, resource_id FROM audit_log WHERE run_id = :r AND action = :a"),
            {"r": str(run_id), "a": RELAUNCH_AUDIT_ACTION},
        ).all()
    assert [(r.actor_subject, r.outcome, r.detail, r.resource_id) for r in rows] == [
        ("system:stranded-runs", "success", {"reason": "handoff_lost", "count": 1}, str(run_id))
    ]


def test_a_run_with_all_its_attempts_used_is_no_longer_listed_or_claimed(run_store, store, engine, tenant):
    run_id = uuid4()
    run_store.create_tool_run(tenant, "clock.now", "{}", run_id)
    age(engine, run_id)
    assert claim(store, tenant, run_id, attempts=1) is not None
    assert listed(store, tenant, attempts=1) == set()
    assert listed(store, tenant, attempts=2) == {str(run_id)}
    assert claim(store, tenant, run_id, attempts=1) is None
    assert listed(store, tenant, attempts=0) == set()


def test_another_tenants_run_is_not_claimed(run_store, store, engine, tenant):
    run_id = uuid4()
    run_store.create_tool_run(tenant, "clock.now", "{}", run_id)
    age(engine, run_id)
    assert claim(store, f"{tenant}_other", run_id) is None
    assert claim(store, tenant, run_id) is not None
