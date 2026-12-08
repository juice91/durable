"""The resource link outbox tick (`eap.iam_link_outbox`): what it tells the policy engine about rows the database
recorded, what it does when the engine cannot be told, and its schedule."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from dbos import DBOS
from sqlalchemy import text

from eap_iam import GrantError, PolicyUnavailable, ResourceRef
from eap_iam.testing import FakePolicyEngine
from eap_worker import grants
from eap_worker.link_outbox import (
    SCHEDULE_ENV,
    SCHEDULE_NAME,
    LinkOutboxConfig,
    LinkOutboxConfigError,
    apply_link_outbox_schedule,
    deliver_links,
    link_outbox,
)
from worker_tests.conftest import wait_for


class Keeping(FakePolicyEngine):
    """An engine that keeps links (as the real one: it can reconcile them). `down` names resource ids it cannot be told
    about; `calls` is every call in order."""

    def __init__(self, tenant: str = "") -> None:
        super().__init__()
        self.tenant = tenant
        self.calls: list[tuple[str, str, str | None]] = []
        self.linked: set[str] = set()
        self.down: set[str] = set()
        self.creators: list[str | None] = []

    async def register_resource(self, resource: ResourceRef, creator=None, parent=None) -> None:
        self._call("link", resource)
        if resource.tenant_id == self.tenant:
            self.creators.append(creator)
        self.linked.add(str(resource.id))

    async def unregister_resource(self, resource: ResourceRef) -> None:
        self._call("unlink", resource)
        self.linked.discard(str(resource.id))

    async def reconcile_links(self, catalog):
        return {}

    def _call(self, op: str, resource: ResourceRef) -> None:
        if str(resource.id) in self.down:
            raise PolicyUnavailable("openfga POST write -> HTTP 503")
        if resource.tenant_id == self.tenant:
            self.calls.append((op, resource.kind, str(resource.id)))


def add_agent(engine, tenant: str, agent_id: str | None = None) -> str:
    agent_id = agent_id or str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO agents (id, tenant_id, name, draft_spec, archived, builtin, created_at, updated_at)"
                 " VALUES (:i, :t, :i, '{}', false, false, now(), now())"),
            {"i": agent_id, "t": tenant},
        )
    return agent_id


def remove_agent(engine, tenant: str, agent_id: str) -> None:
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM agents WHERE tenant_id = :t AND id = :i"), {"t": tenant, "i": agent_id})


def pending(engine, tenant: str) -> list[tuple[str, int, str | None, bool]]:
    with engine.connect() as conn:
        found = conn.execute(
            text("SELECT op, attempts, last_error_code, next_attempt_at > now() FROM authz_link_outbox"
                 " WHERE tenant_id = :t ORDER BY id"), {"t": tenant})
        return [tuple(r) for r in found]


def make_due(engine, tenant: str) -> None:
    with engine.begin() as conn:
        conn.execute(text("UPDATE authz_link_outbox SET next_attempt_at = now() WHERE tenant_id = :t"), {"t": tenant})


@pytest.fixture(autouse=True)
def _empty_outbox(worker):
    with worker.engine.begin() as conn:
        conn.execute(text("DELETE FROM authz_link_outbox"))


def test_a_tick_links_what_was_inserted_and_unlinks_what_was_deleted(worker, tenant):
    policy = Keeping(tenant)
    agent = add_agent(worker.engine, tenant)
    assert asyncio.run(deliver_links(worker.engine, policy)) == {"linked": 1}
    assert policy.calls == [("link", "agent", agent)] and policy.creators == [None]  # the link only, never an owner
    remove_agent(worker.engine, tenant, agent)
    assert asyncio.run(deliver_links(worker.engine, policy)) == {"unlinked": 1}
    assert policy.linked == set() and pending(worker.engine, tenant) == []
    assert asyncio.run(deliver_links(worker.engine, policy)) == {}


def test_a_failed_delivery_keeps_the_row_and_is_retried_later(worker, tenant, caplog):
    policy = Keeping(tenant)
    agent = add_agent(worker.engine, tenant)
    policy.down = {agent}
    assert asyncio.run(deliver_links(worker.engine, policy)) == {"failed": 1}
    assert pending(worker.engine, tenant) == [("link", 1, "PolicyUnavailable", True)]
    assert "openfga POST write -> HTTP 503" in caplog.text and agent not in caplog.text
    policy.down = set()
    assert asyncio.run(deliver_links(worker.engine, policy)) == {}  # not due yet
    make_due(worker.engine, tenant)
    assert asyncio.run(deliver_links(worker.engine, policy)) == {"linked": 1}
    assert policy.linked == {agent} and pending(worker.engine, tenant) == []


@pytest.mark.parametrize("engine_down", [False, True], ids=["engine-up", "first-try-fails"])
def test_insert_then_delete_ends_unlinked(worker, tenant, engine_down):
    policy = Keeping(tenant)
    agent = add_agent(worker.engine, tenant)
    remove_agent(worker.engine, tenant, agent)
    if engine_down:
        policy.down = {agent}
        assert asyncio.run(deliver_links(worker.engine, policy)) == {"failed": 1}
        assert [(op, attempts) for op, attempts, _, _ in pending(worker.engine, tenant)] == [("link", 1), ("unlink", 0)]
        policy.down = set()
        make_due(worker.engine, tenant)
    assert asyncio.run(deliver_links(worker.engine, policy)) == {"linked": 1, "unlinked": 1}
    assert [c[0] for c in policy.calls] == ["link", "unlink"] and policy.linked == set()


def test_an_engine_that_keeps_no_links_drains_the_rows_without_a_call(worker, tenant):
    class Counting(FakePolicyEngine):
        asked = 0

        async def register_resource(self, *args, **kwargs):
            self.asked += 1

        async def unregister_resource(self, *args, **kwargs):
            self.asked += 1

    policy = Counting()
    remove_agent(worker.engine, tenant, add_agent(worker.engine, tenant))
    assert asyncio.run(deliver_links(worker.engine, policy)) == {"drained": 2}
    assert policy.asked == 0 and pending(worker.engine, tenant) == []


def test_a_row_the_engine_cannot_hold_is_dropped(worker, tenant, caplog):
    class Refusing(Keeping):
        async def register_resource(self, resource, creator=None, parent=None):
            raise GrantError("invalid_resource", "an id OpenFGA cannot hold")

    add_agent(worker.engine, tenant)
    assert asyncio.run(deliver_links(worker.engine, Refusing(tenant))) == {"dropped": 1}
    assert pending(worker.engine, tenant) == [] and "invalid_resource" in caplog.text


def test_a_dead_engine_ends_the_pass_after_a_few_failures(worker, tenant):
    policy = Keeping(tenant)
    policy.down = {add_agent(worker.engine, tenant) for _ in range(8)}
    assert asyncio.run(deliver_links(worker.engine, policy)) == {"failed": 5}
    assert sorted(attempts for _, attempts, _, _ in pending(worker.engine, tenant)) == [0, 0, 0, 1, 1, 1, 1, 1]


def test_two_overlapping_ticks_deliver_each_row_once_and_in_order(worker, tenant):
    class Slow(Keeping):
        """The first call waits until the other pass has finished."""

        def __init__(self, tenant: str) -> None:
            super().__init__(tenant)
            self.entered, self.go = asyncio.Event(), asyncio.Event()

        async def register_resource(self, resource, creator=None, parent=None):
            if not self.entered.is_set():
                self.entered.set()
                await self.go.wait()
            await super().register_resource(resource, creator, parent)

    first_agent = add_agent(worker.engine, tenant)

    async def overlap():
        policy = Slow(tenant)
        first = asyncio.create_task(deliver_links(worker.engine, policy))
        await asyncio.wait_for(policy.entered.wait(), 30)
        remove_agent(worker.engine, tenant, first_agent)  # while its link is in flight
        other = add_agent(worker.engine, tenant)
        second = await deliver_links(worker.engine, policy)
        policy.go.set()
        return policy, other, await first, second

    policy, other, first, second = asyncio.run(overlap())
    assert second == {"linked": 1}  # the other agent only: the first one's unlink waits for its link
    assert first == {"linked": 1, "unlinked": 1}
    assert policy.calls == [("link", "agent", other), ("link", "agent", first_agent), ("unlink", "agent", first_agent)]
    assert policy.linked == {other}


def test_the_workflow_delivers_and_the_schedule_is_applied_or_removed(worker, tenant):
    policy = Keeping(tenant)
    grants.set_policy_engine(policy)
    try:
        agent = add_agent(worker.engine, tenant)
        result = DBOS.start_workflow(link_outbox, datetime.now(timezone.utc), {}).get_result()
        assert result == {"linked": 1} and policy.linked >= {agent}
        every_second = LinkOutboxConfig(schedule="* * * * * *")
        assert apply_link_outbox_schedule(every_second) == "applied"
        assert DBOS.get_schedule(SCHEDULE_NAME)["schedule"] == every_second.schedule
        later = add_agent(worker.engine, tenant)
        wait_for(lambda: later in policy.linked, what="a scheduled tick")
        assert apply_link_outbox_schedule(LinkOutboxConfig(off=True)) == "removed"
        assert DBOS.get_schedule(SCHEDULE_NAME) is None
    finally:
        DBOS.delete_schedule(SCHEDULE_NAME)
        grants.set_policy_engine(None)


def test_a_policy_that_cannot_be_loaded_leaves_the_rows(worker, tenant, monkeypatch):
    def broken():
        raise RuntimeError("no engine")

    monkeypatch.setattr("eap_worker.link_outbox.policy_engine", broken)
    add_agent(worker.engine, tenant)
    result = DBOS.start_workflow(link_outbox, datetime.now(timezone.utc), {}).get_result()
    assert result == {"error": 1} and len(pending(worker.engine, tenant)) == 1


def test_the_setting_is_a_cron_or_off():
    assert LinkOutboxConfig.from_env({}).schedule == "*/5 * * * * *"
    assert LinkOutboxConfig.from_env({SCHEDULE_ENV: "off"}).off
    assert LinkOutboxConfig.from_env({SCHEDULE_ENV: "*/30 * * * * *"}).schedule == "*/30 * * * * *"
    with pytest.raises(LinkOutboxConfigError):
        LinkOutboxConfig.from_env({SCHEDULE_ENV: "often"})
