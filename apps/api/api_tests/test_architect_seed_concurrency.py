"""Every API process runs the startup reconcile, and any of them may serve a seed request at the same time: the
built-in agents are repaired and republished once, whoever gets there first."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from eap_api.database import get_engine
from eap_api.services import architect as architect_service
from eap_run_store import definitions

from .run_helpers import PG_URL, requires_pg
from .test_architect_api import _age_architect, _versions, agent_row, api, seed  # noqa: F401  (the fixture)

pytestmark = requires_pg


def _meet_before_locking(monkeypatch) -> None:
    """Make two seeders that both read the stale row arrive at the row lock together. When they cannot both get
    there (one is held back earlier), the barrier gives up after a second and they go on one after the other."""
    barrier = threading.Barrier(2)
    lock_agent = definitions.lock_agent
    met = threading.local()

    def meeting_lock(*args):
        if not getattr(met, "done", False):
            met.done = True
            try:
                barrier.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass
        return lock_agent(*args)

    monkeypatch.setattr(definitions, "lock_agent", meeting_lock)


def _revision(app, agent_id: str) -> int:
    with app.state.database_engine.connect() as conn:
        return conn.execute(text("SELECT revision FROM agents WHERE id = :i"), {"i": agent_id}).scalar_one()


def _twice(work) -> list:
    """`work(engine)` at once from two engines, as two processes would."""
    engines = [get_engine(PG_URL), get_engine(PG_URL)]
    try:
        with ThreadPoolExecutor(2) as pool:
            return [f.result(timeout=60) for f in [pool.submit(work, e) for e in engines]]
    finally:
        for engine in engines:
            engine.dispose()


@pytest.mark.parametrize(
    "work",
    [
        lambda engine, tenant: architect_service.reconcile_all_seeds(engine),
        lambda engine, tenant: architect_service.ensure_seed(engine, tenant, "alice"),
    ],
    ids=["startup-reconcile", "seed-request"],
)
def test_concurrent_seeders_repair_and_publish_once(api, monkeypatch, work):
    client, app, _, tenant_of = api
    tenant, h = tenant_of()
    agent_id = seed(client, h)["architect_agent_id"]
    _age_architect(app, tenant, agent_id)
    versions, revision = len(_versions(app, tenant, "architect")), _revision(app, agent_id)
    _meet_before_locking(monkeypatch)

    _twice(lambda engine: work(engine, tenant))

    assert len(_versions(app, tenant, "architect")) == versions + 1
    assert _revision(app, agent_id) == revision + 2  # one repair of the draft, one publish
    assert len(agent_row(app, tenant, "architect")["draft_spec"]["tools"]) > 0


def test_a_reconcile_waits_for_the_one_that_is_running(api):
    """A process serves only after the reconcile another process runs is over."""
    from eap_run_store.seed_lock import seed_reconcile_lock

    _, app, _, _ = api
    other = get_engine(PG_URL)
    finished = threading.Event()
    try:
        with seed_reconcile_lock(app.state.database_engine):
            waiter = threading.Thread(
                target=lambda: (architect_service.reconcile_all_seeds(other), finished.set()), daemon=True
            )
            waiter.start()
            assert not finished.wait(0.5)
        assert finished.wait(60)
        waiter.join(timeout=10)
    finally:
        other.dispose()
