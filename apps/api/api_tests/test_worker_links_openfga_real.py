"""An agent the worker's Architect saves, asked about through the API under a REAL OpenFGA: linked at once, so a tenant
admin and editor see it and may publish it; one that was never linked comes back with the scheduled reconcile; and rows
written with no registration at all are linked, and unlinked on delete, by the outbox tick.

Needs Postgres and an OpenFGA: skipped unless `EAP_TEST_OPENFGA_URL` or `EAP_TEST_OPENFGA_DOCKER=1` (CI Heavy)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from eap_iam import ResourceRef
from eap_iam_openfga.client import OpenFgaClient
from eap_iam_openfga.engine import OpenFgaPolicy
from eap_run_store import RunActor, RunStore, ScheduleStore
from eap_schemas.architect import Allowlist, AllowlistModel, ArchitectAgentSpec
from eap_worker import grants
from eap_worker.architect_tools import save_agent
from eap_worker.link_outbox import deliver_links
from eap_worker.link_reconcile import reconcile_links
from sqlalchemy import text

from eap_api.deps import iam_of

from .run_helpers import requires_pg
from .test_iam_access_openfga_real import API, subject, world, server  # noqa: F401
from .test_iam_access_openfga_real import _env  # noqa: F401
from .test_iam_access_openfga_real import _grants_world, _wave1_world  # noqa: F401
from .test_iam_p2b_wave1 import World

pytestmark = requires_pg

ALLOWLIST = Allowlist(models=(AllowlistModel(id="test:echo", provider="test"),), default_model="test:echo")


@pytest.fixture
def worker_policy(world: World):  # noqa: F811
    """The engine the worker process would load: its own client (and connections) on the same store and model."""
    policy = OpenFgaPolicy(OpenFgaClient(iam_of(world.app).policy.client.settings))
    grants.set_policy_engine(policy)
    yield policy
    grants.set_policy_engine(None)


def agent_id_of(world: World, name: str) -> str:  # noqa: F811
    """The id, asked of the admin's list: a tenant admin's list is unfiltered, so it names unlinked rows too."""
    listed = world.client.get(f"{API}/agents", headers=world.h("ann"))
    assert listed.status_code == 200, listed.text
    return next(a["id"] for a in listed.json() if a["name"] == name)


def a_run_of(world: World, user: str) -> str:  # noqa: F811
    run_id = uuid.uuid4()
    who = subject(user)
    RunStore(world.app.state.database_engine).create_tool_run(
        world.tenant, "clock.now", "{}", run_id, actor=RunActor(kind="user", subject=who, on_behalf_of=who, roles=("editor",)))
    return str(run_id)


def test_an_agent_the_architect_saves_is_visible_and_publishable(world: World, worker_policy):  # noqa: F811
    run_id = a_run_of(world, "eve")
    engine = world.app.state.database_engine
    saved = asyncio.run(save_agent(
        engine, world.tenant, ArchitectAgentSpec(name="Replier", instructions="Reply."), allowlist=ALLOWLIST,
        run_id=run_id))
    assert saved["status"] == "draft", saved
    agent_id = agent_id_of(world, "Replier")
    for user in ("ann", "eve"):
        assert world.client.get(f"{API}/agents/{agent_id}", headers=world.h(user)).status_code == 200, user
    access = world.client.get(f"{API}/iam/access/agent/{agent_id}", headers=world.h("ann")).json()
    assert access["grants"] == [{"relation": "owner", "subject_type": "user", "subject": subject("eve")}]
    published = world.client.post(f"{API}/agents/{agent_id}/versions", headers=world.h("eve"))
    assert published.status_code == 201, published.text


def test_the_reconcile_makes_an_unlinked_agent_visible(world: World, worker_policy):  # noqa: F811
    class Silent:  # a worker from before the link: nothing is told
        async def register_resource(self, *args, **kwargs) -> None:
            return None

    grants.set_policy_engine(Silent())
    engine = world.app.state.database_engine
    saved = asyncio.run(save_agent(
        engine, world.tenant, ArchitectAgentSpec(name="Orphan", instructions="Reply."), allowlist=ALLOWLIST))
    assert saved["status"] == "draft", saved
    agent_id = agent_id_of(world, "Orphan")
    # What production showed: nobody, the tenant's admin included, holds a right on a resource without its tenant link.
    assert world.client.get(f"{API}/agents/{agent_id}", headers=world.h("ann")).status_code == 404

    async def twice():  # one event loop, as in the worker: the engine's client keeps its connections on it
        return await reconcile_links(engine, worker_policy), await reconcile_links(engine, worker_policy)

    first, second = asyncio.run(twice())
    assert first["added"][world.tenant]["agent"] == 1
    assert second == {"added": {}}
    for user in ("ann", "eve"):
        assert world.client.get(f"{API}/agents/{agent_id}", headers=world.h(user)).status_code == 200, user


def forget_outbox(engine) -> None:
    """Rows other tests left: a pass is bounded in time, and these tests ask about one."""
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM authz_link_outbox"))


def test_an_agent_inserted_by_raw_sql_is_visible_and_publishable_after_one_tick(world: World, worker_policy):  # noqa: F811
    class Silent:
        async def register_resource(self, *args, **kwargs) -> None:
            return None

    grants.set_policy_engine(Silent())
    engine = world.app.state.database_engine
    saved = asyncio.run(save_agent(
        engine, world.tenant, ArchitectAgentSpec(name="Template", instructions="Reply."), allowlist=ALLOWLIST))
    assert saved["status"] == "draft", saved
    forget_outbox(engine)
    made = {user: str(uuid.uuid4()) for user in ("ann", "eve")}
    with engine.begin() as conn:
        for user, agent_id in made.items():
            conn.execute(
                text("INSERT INTO agents (id, tenant_id, name, draft_spec, archived, builtin, created_at, updated_at)"
                     " SELECT :i, tenant_id, :n, jsonb_set(draft_spec, '{name}', to_jsonb(CAST(:label AS text))), false, false,"
                     " now(), now() FROM agents WHERE tenant_id = :t AND name = 'Template'"),
                {"i": agent_id, "n": f"raw-{user}", "label": f"raw-{user}", "t": world.tenant},
            )
    for user, agent_id in made.items():
        assert world.client.get(f"{API}/agents/{agent_id}", headers=world.h(user)).status_code == 404, user
    assert asyncio.run(deliver_links(engine, worker_policy)) == {"linked": 2}
    for user, agent_id in made.items():
        assert world.client.get(f"{API}/agents/{agent_id}", headers=world.h(user)).status_code == 200, user
        published = world.client.post(f"{API}/agents/{agent_id}/versions", headers=world.h(user))
        assert published.status_code == 201, published.text


def test_a_hard_deleted_schedule_leaves_no_tuple(world: World, worker_policy):  # noqa: F811
    engine = world.app.state.database_engine
    forget_outbox(engine)
    workflow_id = str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO workflows (id, tenant_id, name, draft_spec, created_at, updated_at)"
                          " VALUES (:i, :t, 'w', NULL, now(), now())"), {"i": workflow_id, "t": world.tenant})
    schedules = ScheduleStore(engine)
    schedule_id = schedules.create(
        world.tenant, workflow_id, name="n", cron="0 3 * * *", timezone="UTC", input={},
        next_fire_at=datetime(2100, 1, 1, tzinfo=timezone.utc))["id"]
    ref = ResourceRef("schedule", str(schedule_id), world.tenant)
    key = {"object": f"schedule:{world.tenant}/{schedule_id}"}

    async def lifecycle():  # one event loop: the engine's client keeps its connections on it
        linked = await deliver_links(engine, worker_policy)
        await worker_policy.register_resource(ref, subject("eve"))  # the owner an application create writes
        held = await worker_policy.client.read(key)
        assert schedules.delete(world.tenant, str(schedule_id))
        unlinked = await deliver_links(engine, worker_policy)
        return linked, held, unlinked, await worker_policy.client.read(key)

    linked, held, unlinked, left = asyncio.run(lifecycle())
    assert linked == {"linked": 2} and unlinked == {"unlinked": 1}
    assert {t.relation for t in held} == {"tenant", "owner"} and left == []
