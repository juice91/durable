"""A run found under a derived id is adopted only when it is the run the caller would have created."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from eap_run_store import DerivedRunMismatch, RunIdConflict, RunStore, is_transient, require_derived_run
from eap_schemas.run_options import RunOptions


@pytest.fixture
def store(engine):
    return RunStore(engine)


@pytest.fixture
def tenant(engine):
    value = f"t_derived_{uuid.uuid4().hex[:10]}"
    yield value
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t AND parent_run_id IS NOT NULL"), {"t": value})
        conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": value})


def _parent(store, tenant) -> uuid.UUID:
    run_id = uuid.uuid4()
    store.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", run_id)
    return run_id


AGENT, OTHER = str(uuid.uuid4()), str(uuid.uuid4())


def _child(store, tenant, parent, child, **over):
    values = {"agent_id": AGENT, "agent_version": 1, "input": "task", "step": "ask"} | over
    return store.create_child_agent_run(
        tenant, values["agent_id"], values["agent_version"], values["input"], child, parent, values["step"]
    )


def test_the_same_child_is_found_again(store, tenant):
    parent, child = _parent(store, tenant), uuid.uuid4()
    assert _child(store, tenant, parent, child) == (child, True)
    assert _child(store, tenant, parent, child) == (child, False)
    # A replay may have resolved a newer "latest" version; the stored one is for the caller to check.
    assert _child(store, tenant, parent, child, agent_version=2) == (child, False)


@pytest.mark.parametrize("over", [{"agent_id": OTHER}, {"input": "another task"}, {"step": "other_step"}])
def test_a_child_that_differs_is_not_adopted(store, tenant, over):
    parent, child = _parent(store, tenant), uuid.uuid4()
    _child(store, tenant, parent, child)
    with pytest.raises(DerivedRunMismatch):
        _child(store, tenant, parent, child, **over)


def test_a_run_without_a_parent_is_not_adopted_as_a_child(store, tenant):
    parent, child = _parent(store, tenant), uuid.uuid4()
    store.create_run(tenant, uuid.UUID(AGENT), 1, "task", child)
    with pytest.raises(DerivedRunMismatch):
        _child(store, tenant, parent, child)
    with pytest.raises(DerivedRunMismatch):
        store.create_child_workflow_run(tenant, uuid.uuid4(), 1, "{}", child, parent, "ask")


def test_another_tenants_run_is_not_adopted(store, tenant):
    parent, child = _parent(store, tenant), uuid.uuid4()
    other = tenant + "_other"
    store.create_run(other, uuid.UUID(AGENT), 1, "task", child)
    try:
        with pytest.raises(DerivedRunMismatch) as caught:
            _child(store, tenant, parent, child)
        assert isinstance(caught.value, RunIdConflict) and caught.value.code == "derived_run_mismatch"
    finally:
        with store.Session() as session:
            session.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": other})
            session.commit()


@pytest.mark.parametrize("over", [{"workflow": OTHER}, {"version": 2}, {"input": '{"a":2}'}])
def test_an_eval_workflow_case_that_differs_is_not_adopted(store, tenant, over):
    parent, child, case = _parent(store, tenant), uuid.uuid4(), uuid.uuid4()
    values = {"workflow": AGENT, "version": 1, "input": '{"a":1}'}

    def create(v):
        return store.create_eval_workflow_child_run(tenant, parent, case, v["workflow"], v["version"], v["input"], child)

    create(values)
    assert create(values) == (child, False)
    with pytest.raises(DerivedRunMismatch):
        create(values | over)


@pytest.mark.parametrize(
    "over", [{"agent": OTHER}, {"version": 2}, {"input": "other"}, {"version": None, "draft": {"name": "d"}}]
)
def test_an_eval_agent_case_that_differs_is_not_adopted(store, tenant, over):
    parent, child, case = _parent(store, tenant), uuid.uuid4(), uuid.uuid4()
    values = {"agent": AGENT, "version": 1, "input": "q", "draft": None}

    def create(v):
        return store.create_eval_child_run(
            tenant, parent, case, v["agent"], v["version"], v["input"], child, options=RunOptions(draft_spec=v["draft"])
        )

    create(values)
    assert create(values) == (child, False)
    with pytest.raises(DerivedRunMismatch):
        create(values | over)


def test_require_derived_run_names_the_fields_and_compares_ids_by_value():
    ident = uuid.uuid4()
    row = {"id": "r", "kind": "agent", "agent_id": str(ident), "parent_run_id": None}
    assert require_derived_run(row, kind="agent", agent_id=str(ident).upper(), parent_run_id=None) is row
    with pytest.raises(DerivedRunMismatch) as caught:
        require_derived_run(row, kind="workflow", parent_run_id=uuid.uuid4())
    assert caught.value.fields == ("kind", "parent_run_id")
    with pytest.raises(DerivedRunMismatch):
        require_derived_run(None, kind="agent")


def test_a_mismatch_is_not_a_transient_error(store, tenant):
    """The worker retries a persistence step on a transient database error only: a refused adoption is final."""
    parent, child = _parent(store, tenant), uuid.uuid4()
    _child(store, tenant, parent, child)
    with pytest.raises(DerivedRunMismatch) as differs:
        _child(store, tenant, parent, child, input="another task")
    other = tenant + "_other"
    taken = uuid.uuid4()
    store.create_run(other, uuid.UUID(AGENT), 1, "task", taken)
    try:
        with pytest.raises(DerivedRunMismatch) as foreign:
            _child(store, tenant, parent, taken)
    finally:
        with store.Session() as session:
            session.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": other})
            session.commit()
    assert not is_transient(differs.value) and not is_transient(foreign.value)
