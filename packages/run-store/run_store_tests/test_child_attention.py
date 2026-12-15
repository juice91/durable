"""A run that ended does not guess about the runs below it.

The stranded sweep counts a child's open write only once that child has ended, and a run's read names a run below it that
ended `needs_attention` (`child_attention_run_id`, derived at read time)."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from eap_db.testing import delete_tenant_rows
from eap_run_store import PostgresSideEffectStore

QUIET = timedelta(minutes=5)
ERROR = "ToolError: the downstream service is unavailable"
FIELD = "child_attention_run_id"


@pytest.fixture
def tenants(engine):
    made: list[str] = []

    def new() -> str:
        made.append(f"test_tenant_{uuid4().hex[:8]}")
        return made[-1]

    yield new
    with engine.begin() as conn:
        for tenant_id in made:
            delete_tenant_rows(conn, tenant_id, "audit_log", "execution_events", "side_effects")
            conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant_id})


@pytest.fixture
def tenant(tenants):
    return tenants()


def _run(run_store, tenant):
    run_id = uuid4()
    run_store.create_run(tenant, uuid4(), 1, "hi", run_id)
    run_store.mark_running(tenant, run_id)
    return run_id


def _child(run_store, tenant, parent):
    child = uuid4()
    run_store.create_child_agent_run(tenant, uuid4(), 1, "hi", child, str(parent), "call_1")
    run_store.mark_running(tenant, child)
    return child


def _open_write(engine, tenant, run_id):
    PostgresSideEffectStore(engine, tenant, run_id=None).reserve(f"{run_id}:tool")


def _end(run_store, tenant, run_id, status="failed"):
    run_store.finish_with_end(tenant, run_id, status, "ok" if status != "failed" else None,
                              ERROR if status == "failed" else None)


def _attention(run_store, engine, tenant, run_id):
    """End the run `needs_attention`: it fails while a write of its own is open."""
    _open_write(engine, tenant, run_id)
    _end(run_store, tenant, run_id)
    assert run_store.get_run(tenant, run_id)["status"] == "needs_attention"


def _sweep(run_store, engine, tenant, run_id):
    with engine.begin() as conn:
        conn.execute(text("UPDATE runs SET updated_at = now() - interval '1 hour', heartbeat_at = NULL"
                          " WHERE tenant_id = :t AND id = :r"), {"t": tenant, "r": str(run_id)})
    return run_store.finish_stranded(tenant, run_id, quiet_for=QUIET, reason="gone")


def _named(run_store, tenant, run_id):
    found = run_store.get_run(tenant, run_id)[FIELD]
    return None if found is None else str(found)


# ------------------------------------------------------------------------- the stranded sweep


def test_a_lost_parent_does_not_guess_about_a_child_that_is_still_alive(run_store, engine, tenant):
    top = _run(run_store, tenant)
    child = _child(run_store, tenant, top)
    _open_write(engine, tenant, child)

    assert _sweep(run_store, engine, tenant, top) == "failed"
    assert _named(run_store, tenant, top) is None

    PostgresSideEffectStore(engine, tenant, run_id=None).complete(f"{child}:tool", {"ok": True})
    _end(run_store, tenant, child, "completed")
    assert _named(run_store, tenant, top) is None


@pytest.mark.parametrize("child_status", ["failed", "completed"])
def test_a_lost_parent_counts_the_open_write_of_a_child_that_ended(run_store, engine, tenant, child_status):
    top = _run(run_store, tenant)
    child = _child(run_store, tenant, top)
    _open_write(engine, tenant, child)
    _end(run_store, tenant, child, child_status)

    assert _sweep(run_store, engine, tenant, top) == "needs_attention"


def test_a_lost_parent_counts_an_ended_grandchild_below_a_live_child(run_store, engine, tenant):
    top = _run(run_store, tenant)
    child = _child(run_store, tenant, top)
    grandchild = _child(run_store, tenant, child)
    _open_write(engine, tenant, grandchild)
    _end(run_store, tenant, grandchild)

    assert _sweep(run_store, engine, tenant, top) == "needs_attention"


def test_when_both_are_lost_the_child_needs_attention_and_the_parent_names_it(run_store, engine, tenant):
    top = _run(run_store, tenant)
    child = _child(run_store, tenant, top)
    _open_write(engine, tenant, child)

    assert _sweep(run_store, engine, tenant, top) == "failed"
    assert _sweep(run_store, engine, tenant, child) == "needs_attention"
    assert _named(run_store, tenant, top) == str(child)


def test_a_lost_parents_own_open_write_still_needs_attention(run_store, engine, tenant):
    top = _run(run_store, tenant)
    _open_write(engine, tenant, top)
    assert _sweep(run_store, engine, tenant, top) == "needs_attention"


# ------------------------------------------------------------------------- the derived field


def test_a_run_without_children_names_none(run_store, tenant):
    top = _run(run_store, tenant)
    _end(run_store, tenant, top)
    assert _named(run_store, tenant, top) is None


@pytest.mark.parametrize("child_status", ["completed", "failed", "running"])
def test_a_child_that_did_not_end_needs_attention_is_not_named(run_store, tenant, child_status):
    top = _run(run_store, tenant)
    child = _child(run_store, tenant, top)
    if child_status != "running":
        _end(run_store, tenant, child, child_status)
    _end(run_store, tenant, top)
    assert _named(run_store, tenant, top) is None


@pytest.mark.parametrize("status", ["failed", "completed", "skipped"])
def test_an_ended_run_names_its_child_that_needs_attention(run_store, engine, tenant, status):
    top = _run(run_store, tenant)
    child = _child(run_store, tenant, top)
    _end(run_store, tenant, top, status)
    _attention(run_store, engine, tenant, child)  # a background child may end later

    assert run_store.get_run(tenant, top)["status"] == status
    assert run_store.get_run(tenant, top)["display_status"] == status
    assert _named(run_store, tenant, top) == str(child)


def test_any_depth_counts_and_the_nearest_is_named(run_store, engine, tenant):
    top = _run(run_store, tenant)
    child = _child(run_store, tenant, top)
    grandchild = _child(run_store, tenant, child)
    later = _child(run_store, tenant, top)  # nearer than the grandchild, though created after it
    _attention(run_store, engine, tenant, grandchild)
    _end(run_store, tenant, child, "completed")
    _end(run_store, tenant, top)
    assert _named(run_store, tenant, top) == str(grandchild)

    _attention(run_store, engine, tenant, later)
    assert _named(run_store, tenant, top) == str(later)


def test_of_several_at_one_depth_the_first_created_is_named(run_store, engine, tenant):
    top = _run(run_store, tenant)
    children = [_child(run_store, tenant, top) for _ in range(3)]
    for child in reversed(children):
        _attention(run_store, engine, tenant, child)
    _end(run_store, tenant, top)
    assert _named(run_store, tenant, top) == str(children[0])


def test_each_tenant_reads_only_its_own_tree(run_store, engine, tenants):
    """(tenant_id, parent_run_id) is a foreign key, so no run is a child of another tenant's run."""
    mine, other = tenants(), tenants()
    top, their_top = _run(run_store, mine), _run(run_store, other)
    their_child = _child(run_store, other, their_top)
    _attention(run_store, engine, other, their_child)
    _end(run_store, mine, top)
    _end(run_store, other, their_top)

    assert _named(run_store, mine, top) is None
    assert run_store.get_run(mine, their_top) is None
    assert [row[FIELD] for row in run_store.list_runs(mine)] == [None]


def test_a_run_that_needs_attention_itself_names_none(run_store, engine, tenant):
    top = _run(run_store, tenant)
    child = _child(run_store, tenant, top)
    _attention(run_store, engine, tenant, child)
    _attention(run_store, engine, tenant, top)
    assert _named(run_store, tenant, top) is None


def test_a_run_that_is_still_running_names_none(run_store, engine, tenant):
    top = _run(run_store, tenant)
    child = _child(run_store, tenant, top)
    _attention(run_store, engine, tenant, child)
    assert _named(run_store, tenant, top) is None


def test_the_list_says_what_the_single_read_says_in_a_fixed_number_of_queries(run_store, engine, tenant):
    def make():
        top = _run(run_store, tenant)
        child = _child(run_store, tenant, top)
        _attention(run_store, engine, tenant, child)
        _end(run_store, tenant, top)

    def listed():
        statements: list[str] = []
        record = lambda *args: statements.append(args[2])  # noqa: E731
        event.listen(run_store.engine, "before_cursor_execute", record)
        try:
            rows = run_store.list_runs(tenant)
        finally:
            event.remove(run_store.engine, "before_cursor_execute", record)
        return rows, len(statements)

    make()
    one_row, one_count = listed()
    for _ in range(3):
        make()
    rows, count = listed()
    assert (len(one_row), len(rows)) == (1, 4)
    assert count == one_count
    for row in rows:
        assert row[FIELD] is not None
        assert str(row[FIELD]) == _named(run_store, tenant, row["id"])
