"""The tables of an agent that manages workflows (migration 0051) and the run it acts in."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from eap_db.testing import delete_tenant_rows
from eap_run_store import AgentSupervisionStore, Assessment, RunStore
from eap_run_store.actor import RunActor
from eap_schemas.run_options import RunOptions

SPEC = {"name": "Bot", "tools": ["workflows.manage"]}
ANN = RunActor(kind="user", subject="ann", on_behalf_of="ann", roles=("editor",))


@pytest.fixture
def store(engine, test_tenant):
    yield AgentSupervisionStore(engine)
    with engine.begin() as conn:
        delete_tenant_rows(conn, test_tenant, "agent_workflows", "agent_action_assessments", "runs")


def draft_run(engine, tenant: str, actor: RunActor | None = ANN) -> str:
    run_id = uuid.uuid4()
    RunStore(engine).create_run(tenant, uuid.uuid4(), None, "hi", run_id, options=RunOptions(draft_spec=SPEC), actor=actor)
    return str(run_id)


def test_a_live_run_with_its_spec_and_root_actor(store, engine, test_tenant):
    root = draft_run(engine, test_tenant)
    child = uuid.uuid4()
    RunStore(engine).create_child_agent_run(test_tenant, uuid.uuid4(), 1, "hi", child, root, "s1")
    found = store.managing_run(test_tenant, root)
    assert found is not None and found.is_draft and found.spec == SPEC and found.manages_workflows
    assert (found.root.run_id, found.root.started_by_kind, found.root.on_behalf_of, found.root.roles) == (
        root, "user", "ann", ("editor",))
    assert store.managing_run("another-tenant", root) is None
    # A child whose agent version does not exist has no spec to act by.
    assert store.managing_run(test_tenant, str(child)) is None
    with engine.begin() as conn:
        conn.execute(text("UPDATE runs SET status = 'completed' WHERE id = :r"), {"r": root})
    assert store.managing_run(test_tenant, root) is None


def test_a_run_an_api_key_started_names_it_through_its_children(store, engine, test_tenant):
    root = draft_run(engine, test_tenant, RunActor(kind="api_key", subject="k1", key_id="k1"))
    found = store.managing_run(test_tenant, root)
    assert found is not None and found.key_id == "k1"
    legacy = draft_run(engine, test_tenant, RunActor(kind="api_key", subject="k0"))  # from before 0050
    assert store.managing_run(test_tenant, legacy).key_id == "k0"
    person = draft_run(engine, test_tenant)
    assert store.managing_run(test_tenant, person).key_id is None


def test_the_workflows_an_agent_manages(store, test_tenant):
    store.saved_draft(test_tenant, "a1", "w1", "h1", created=True)
    store.saved_draft(test_tenant, "a1", "w1", "h2")  # a later save never takes `created` back
    store.saved_draft(test_tenant, "a1", "w2", "h3")
    assert store.created_by(test_tenant, "a1") == {"w1"}
    assert store.created_by(test_tenant, "a2") == set() and store.managed("another-tenant", "a1", "w1") is None
    store.approved_publish(test_tenant, "a1", "w1", 3)
    store.approved_publish(test_tenant, "a1", "w1", 9)  # the first approved publish stays
    found = store.managed(test_tenant, "a1", "w1")
    assert found is not None and (found.created, found.draft_hash, found.approved_version) == (True, "h2", 3)


def test_what_a_card_showed_never_changes(store, test_tenant):
    first = Assessment("publish", "args", "subject", True, ("why",), "Publish it.")
    assert store.record_assessment(test_tenant, "r1", "c1", first) == first
    second = Assessment("publish", "args", "other", False, (), "Changed.")
    assert store.record_assessment(test_tenant, "r1", "c1", second) == first
    assert store.assessment("another-tenant", "r1", "c1") is None


def test_a_voided_assessment_matches_no_subject(store, test_tenant):
    store.record_assessment(test_tenant, "r1", "c1", Assessment("publish", "args", "subject", True, ("why",), "Publish it."))
    store.void_assessment("another-tenant", "r1", "c1")  # not its tenant's: nothing changes
    assert store.assessment(test_tenant, "r1", "c1").subject_hash == "subject"
    store.void_assessment(test_tenant, "r1", "c1")
    kept = store.assessment(test_tenant, "r1", "c1")
    assert kept.subject_hash == "void" and (kept.args_hash, kept.reasons) == ("args", ("why",))
    store.void_assessment(test_tenant, "r1", "no-such-call")  # nothing to void is not an error
