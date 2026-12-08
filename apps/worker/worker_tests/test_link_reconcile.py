"""The scheduled IAM link reconcile (`eap.iam_link_reconcile`): what it adds, when it does nothing, and its schedule."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from dbos import DBOS

from eap_iam import PolicyUnavailable, ResourceCatalog
from eap_iam.testing import FakePolicyEngine
from eap_run_store.link_lock import link_reconcile_lock
from eap_worker import grants
from eap_worker.link_reconcile import (
    SCHEDULE_ENV,
    SCHEDULE_NAME,
    LinkReconcileConfig,
    LinkReconcileConfigError,
    apply_link_reconcile_schedule,
    link_reconcile,
    reconcile_links,
)
from worker_tests.conftest import wait_for


class Linking(FakePolicyEngine):
    """Keeps links like a real engine: what the catalog lists and it lacks is added, nothing is removed."""

    def __init__(self, held: set | None = None, fail: bool = False) -> None:
        super().__init__()
        self.held = set(held or ())
        self.fail = fail
        self.passes = 0

    async def reconcile_links(self, catalog: ResourceCatalog) -> dict[str, dict[str, int]]:
        self.passes += 1
        if self.fail:
            raise PolicyUnavailable("openfga POST read -> HTTP 503")
        added: dict[str, dict[str, int]] = {}
        for e in catalog.entries():
            if (key := (e.tenant_id, e.kind, e.id)) not in self.held:
                self.held.add(key)
                kinds = added.setdefault(e.tenant_id, {})
                kinds[e.kind] = kinds.get(e.kind, 0) + 1
        return added


@pytest.fixture
def agent(worker, tenant) -> str:
    from sqlalchemy import text

    agent_id = str(uuid.uuid4())
    with worker.engine.begin() as conn:
        conn.execute(
            text("INSERT INTO agents (id, tenant_id, name, draft_spec, archived, builtin, created_at, updated_at)"
                 " VALUES (:i, :t, 'a', '{}', false, false, now(), now())"),
            {"i": agent_id, "t": tenant},
        )
    return agent_id


def test_a_pass_adds_the_missing_link_once_and_removes_nothing(worker, tenant, agent, caplog):
    stale = (tenant, "agent", "deleted-long-ago")
    policy = Linking({stale})
    first = asyncio.run(reconcile_links(worker.engine, policy))
    assert first["added"][tenant] == {"agent": 1}
    assert {(tenant, "agent", agent), stale} <= policy.held
    assert f"tenant={tenant} agent=1" in caplog.text and agent not in caplog.text
    assert asyncio.run(reconcile_links(worker.engine, policy)) == {"added": {}}


def test_an_engine_without_links_is_left_alone(worker):
    assert asyncio.run(reconcile_links(worker.engine, FakePolicyEngine())) == {"skipped": "no_links"}


def test_two_passes_never_run_at_once(worker):
    policy = Linking()
    with link_reconcile_lock(worker.engine) as held:
        assert held
        assert asyncio.run(reconcile_links(worker.engine, policy)) == {"skipped": "running"}
    assert policy.passes == 0
    assert "added" in asyncio.run(reconcile_links(worker.engine, policy))
    assert policy.passes == 1


@pytest.mark.parametrize("fail", [False, True], ids=["adds", "engine-down"])
def test_the_workflow_runs_a_pass_and_survives_a_dead_engine(worker, tenant, agent, fail):
    policy = Linking(fail=fail)
    grants.set_policy_engine(policy)
    try:
        result = DBOS.start_workflow(link_reconcile, datetime.now(timezone.utc), {}).get_result()
    finally:
        grants.set_policy_engine(None)
    if fail:
        assert result == {"failed": "openfga POST read -> HTTP 503"}
    else:
        assert result["added"][tenant] == {"agent": 1}


def test_the_schedule_is_applied_and_run_once_under_an_engine_with_links(worker, tenant, agent):
    policy = Linking()
    grants.set_policy_engine(policy)
    try:
        yearly = LinkReconcileConfig(schedule="0 0 0 1 1 *")
        assert apply_link_reconcile_schedule(yearly) == "applied"
        assert DBOS.get_schedule(SCHEDULE_NAME)["schedule"] == yearly.schedule
        wait_for(lambda: (tenant, "agent", agent) in policy.held, what="the pass at start")
        assert apply_link_reconcile_schedule(LinkReconcileConfig(off=True)) == "removed"
        assert DBOS.get_schedule(SCHEDULE_NAME) is None
    finally:
        DBOS.delete_schedule(SCHEDULE_NAME)
        grants.set_policy_engine(None)


def test_nothing_is_scheduled_under_openaccess(worker, monkeypatch):
    monkeypatch.delenv("EAP_IAM_POLICY", raising=False)
    grants.set_policy_engine(None)
    try:
        DBOS.apply_schedules(
            [{"schedule_name": SCHEDULE_NAME, "workflow_fn": link_reconcile, "schedule": "0 0 0 1 1 *", "context": {}}]
        )
        assert apply_link_reconcile_schedule(LinkReconcileConfig()) == "removed"
        assert DBOS.get_schedule(SCHEDULE_NAME) is None
    finally:
        grants.set_policy_engine(None)


def test_the_setting_is_a_cron_or_off():
    assert LinkReconcileConfig.from_env({}).schedule == "0 40 * * * *"
    assert LinkReconcileConfig.from_env({SCHEDULE_ENV: "off"}).off
    assert LinkReconcileConfig.from_env({SCHEDULE_ENV: "0 5 * * * *"}).schedule == "0 5 * * * *"
    with pytest.raises(LinkReconcileConfigError):
        LinkReconcileConfig.from_env({SCHEDULE_ENV: "hourly"})
