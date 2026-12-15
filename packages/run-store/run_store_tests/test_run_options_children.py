"""Every child creator gives the child the options its parent's `inherit` flags allow, and no others."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from eap_run_store import RunStore
from eap_run_store.run_options import from_columns
from eap_schemas.evals import EvalSuiteSnapshot
from eap_schemas.run_options import RunOptions

PARENT_OPTIONS = RunOptions(
    request_context={"customer": "Ada"},
    client_context=[{"description": "cart", "value": "3 items"}],
    model_settings={"temperature": 0.2},
    draft_spec={"name": "draft"},
    model_id="test:echo",
    model_overridden=True,
    client_tools=[{"name": "weather"}],
    client_tool_results=[{"tool_call_id": "c1"}],
    pause_after_each_step=True,
)


@pytest.fixture
def store(engine):
    return RunStore(engine)


@pytest.fixture
def tenant(engine):
    value = f"t_opts_{uuid.uuid4().hex[:10]}"
    yield value
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"), {"t": value})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": value})


def _stored(store, tenant, run_id) -> RunOptions:
    return from_columns(store.get_run(tenant, run_id))


def _snapshot(suite_id: uuid.UUID, case_id: uuid.UUID) -> str:
    return EvalSuiteSnapshot(
        suite_id=suite_id, name="s", max_concurrency=1,
        cases=[{"id": case_id, "position": 0, "name": "c", "input": "hi"}],
    ).canonical_json()


def test_a_run_stores_every_option_it_was_created_with(store, tenant):
    run_id = uuid.uuid4()
    store.create_run(tenant, uuid.uuid4(), None, "hi", run_id, options=PARENT_OPTIONS)
    assert _stored(store, tenant, run_id) == PARENT_OPTIONS
    assert store.run_options(tenant, run_id) == PARENT_OPTIONS
    assert store.run_options(tenant, uuid.uuid4()) == RunOptions()  # unknown run: the defaults


def test_an_existing_run_keeps_the_options_it_was_created_with(store, tenant):
    run_id, agent = uuid.uuid4(), uuid.uuid4()
    store.create_run(tenant, agent, 1, "hi", run_id, options=RunOptions(model_id="test:first"))
    assert store.create_run(tenant, agent, 1, "hi", run_id, options=RunOptions(model_id="test:second")) == (run_id, False)
    assert store.run_options(tenant, run_id) == RunOptions(model_id="test:first")


def test_a_workflow_run_records_pause_after_each_step(store, tenant):
    run_id = uuid.uuid4()
    store.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", run_id, options=RunOptions(pause_after_each_step=True))
    assert store.run_options(tenant, run_id) == RunOptions(pause_after_each_step=True)


def test_each_child_creator_gives_the_inherited_options_of_its_parent(store, tenant):
    parent = uuid.uuid4()
    store.create_run(tenant, uuid.uuid4(), None, "hi", parent, options=PARENT_OPTIONS)
    expected = PARENT_OPTIONS.for_child()

    agent_child, workflow_child = uuid.uuid4(), uuid.uuid4()
    store.create_child_agent_run(tenant, uuid.uuid4(), 1, "task", agent_child, parent, "step_a")
    store.create_child_workflow_run(tenant, uuid.uuid4(), 1, "{}", workflow_child, parent, "step_b")
    assert _stored(store, tenant, agent_child) == expected
    assert _stored(store, tenant, workflow_child) == expected

    # An eval run is the parent of its case runs.
    suite, case, eval_run = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    store.create_eval_run(
        tenant, uuid.uuid4(), None, suite, _snapshot(suite, case), eval_run, options=RunOptions(draft_spec={"name": "d"})
    )
    eval_agent_child, eval_workflow_child = uuid.uuid4(), uuid.uuid4()
    store.create_eval_child_run(tenant, eval_run, case, uuid.uuid4(), 1, "hi", eval_agent_child)
    store.create_eval_workflow_child_run(tenant, eval_run, case, uuid.uuid4(), 1, "{}", eval_workflow_child)
    eval_expected = store.run_options(tenant, eval_run).for_child()
    assert _stored(store, tenant, eval_agent_child) == eval_expected
    assert _stored(store, tenant, eval_workflow_child) == eval_expected


def test_an_eval_case_run_takes_the_draft_snapshot_the_step_names(store, tenant):
    suite, case, eval_run, child = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    draft = {"name": "draft"}
    store.create_eval_run(tenant, uuid.uuid4(), None, suite, _snapshot(suite, case), eval_run, options=RunOptions(draft_spec=draft))
    store.create_eval_child_run(
        tenant, eval_run, case, uuid.uuid4(), None, "hi", child, options=RunOptions(draft_spec=draft)
    )
    assert store.run_options(tenant, child) == RunOptions(draft_spec=draft)
    with pytest.raises(ValueError):  # neither a version nor a draft
        store.create_eval_child_run(tenant, eval_run, case, uuid.uuid4(), None, "hi", uuid.uuid4())
