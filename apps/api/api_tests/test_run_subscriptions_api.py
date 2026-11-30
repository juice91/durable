"""Run subscriptions over REST and the MCP control endpoint: CRUD, validation, authorisation, tenant scoping."""

from __future__ import annotations

import uuid

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam import Decision

from eap_run_store import RunSubscriptionStore

from .iam_model_engine import AllowAll
from .mcp_control_helpers import _serve
from .run_helpers import requires_pg

pytestmark = requires_pg
API = "/run-subscriptions"
CONTEXT_AGENT = {
    "name": "Needs", "instructions": "x", "model": {"provider": "test", "name": "echo"},
    "context_fields": [{"name": "region", "type": "string", "required": True}],
}


class Deny(AllowAll):
    """Allows everything except the (action, kind) pairs in `denied`."""

    def __init__(self, *denied: tuple[str, str]) -> None:
        super().__init__()
        self.denied = set(denied)

    async def check(self, principal, action, resource):
        return Decision(allowed=(action, resource.kind) not in self.denied, reason="test")


@pytest.fixture
def world():
    gen = _serve()
    found = next(gen)
    yield found
    engine = found.app.state.database_engine
    for tenant in found.tenants:
        with engine.begin() as conn:
            delete_tenant_rows(conn, tenant, "run_subscription_deliveries", "run_subscriptions", "audit_log")
    next(gen, None)


class Bot:
    """A tenant's published agent, a conversation with it, and a published workflow."""

    def __init__(self, world, user: str = "alice") -> None:
        self.world = world
        self.tenant, self.h = world.tenant_of(user)
        self.agent_id = world.publish_agent(self.h)
        self.workflow_id = world.publish_workflow(self.h, self.agent_id)
        self.conversation_id = self.conversation(self.agent_id)

    def conversation(self, agent_id: str) -> str:
        r = self.post(f"/agents/{agent_id}/conversations", {})
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def request(self, method: str, url: str, body=None, headers=None):
        with self.world.rest() as c:
            return c.request(method, url, json=body, headers=headers or self.h)

    def post(self, url, body, headers=None):
        return self.request("POST", url, body, headers)

    def get(self, url, headers=None):
        return self.request("GET", url, None, headers)

    def body(self, **over) -> dict:
        return {"conversation_id": self.conversation_id, "source": {"workflow_id": self.workflow_id}} | over

    def create(self, **over):
        return self.post(API, self.body(**over))

    def schedule(self) -> str:
        r = self.post(f"/workflows/{self.workflow_id}/schedules",
                      {"name": f"s{uuid.uuid4().hex[:6]}", "cron": "0 3 * * *", "input": {"q": "x"}})
        assert r.status_code == 201, r.text
        return r.json()["id"]


def test_create_list_get_update_delete(world):
    bot = Bot(world)
    r = bot.create()
    assert r.status_code == 201, r.text
    sub = r.json()
    assert sub["source"] == {"workflow_id": bot.workflow_id, "schedule_id": None}
    assert sub["agent_id"] == bot.agent_id and sub["conversation_id"] == bot.conversation_id
    assert sub["on"] == ["completed", "failed"] and sub["enabled"] is True and sub["disabled_reason"] is None
    assert sub["workflow_name"] == "Echo flow" and sub["created_by"] == "user:alice"
    assert "creator_roles" not in sub and "creator_key_id" not in sub
    for query in ("", f"?agent_id={bot.agent_id}", f"?workflow_id={bot.workflow_id}",
                  f"?conversation_id={bot.conversation_id}"):
        assert [i["id"] for i in bot.get(API + query).json()["items"]] == [sub["id"]]
    assert bot.get(f"{API}?agent_id={uuid.uuid4()}").json()["items"] == []
    assert bot.get(f"{API}/{sub['id']}").json() == sub
    assert bot.get(f"{API}/{sub['id']}/deliveries").json() == {"items": []}
    patched = bot.request("PATCH", f"{API}/{sub['id']}", {"on": ["cancelled", "skipped"], "enabled": False})
    assert patched.status_code == 200, patched.text
    assert patched.json()["on"] == ["skipped", "cancelled"] and patched.json()["enabled"] is False
    assert bot.request("DELETE", f"{API}/{sub['id']}").status_code == 204
    assert bot.get(f"{API}/{sub['id']}").status_code == 404
    actions = {r[0] for r in world.sql(
        "SELECT action FROM audit_log WHERE tenant_id = :t AND resource_kind = 'run-subscriptions'", t=bot.tenant)}
    assert len(actions) == 3  # create, update and delete are each recorded


def test_a_schedule_source_records_its_workflow(world):
    bot = Bot(world)
    schedule_id = bot.schedule()
    r = bot.create(source={"schedule_id": schedule_id})
    assert r.status_code == 201, r.text
    assert r.json()["source"] == {"workflow_id": bot.workflow_id, "schedule_id": schedule_id}


def test_refusals(world):
    bot = Bot(world)
    assert bot.create(conversation_id=str(uuid.uuid4())).status_code == 404
    assert bot.create(source={"workflow_id": str(uuid.uuid4())}).status_code == 404
    assert bot.create(source={"schedule_id": str(uuid.uuid4())}).status_code == 404
    assert bot.create(source={}).status_code == 422
    assert bot.create(on=["running"]).status_code == 422
    assert bot.request("PATCH", f"{API}/{uuid.uuid4()}", {"enabled": False}).status_code == 404
    assert bot.request("DELETE", f"{API}/{uuid.uuid4()}").status_code == 404
    assert bot.create().status_code == 201
    twice = bot.create()
    assert twice.status_code == 409 and twice.json()["code"] == "subscription_exists", twice.text

    unpublished = bot.post("/agents", {"spec": {**CONTEXT_AGENT, "name": "Draft", "context_fields": []}}).json()["id"]
    r = bot.create(conversation_id=bot.conversation(unpublished))
    assert r.status_code == 409 and r.json()["code"] == "agent_not_published", r.text
    needs = world.publish_agent(bot.h, CONTEXT_AGENT)
    r = bot.create(conversation_id=bot.conversation(needs))
    assert r.status_code == 422 and r.json()["code"] == "agent_requires_request_context", r.text
    other = world.publish_agent(bot.h, {**CONTEXT_AGENT, "name": "Gone", "context_fields": []})
    gone = bot.conversation(other)
    assert bot.post(f"/agents/{other}/archive", None).status_code == 200
    r = bot.create(conversation_id=gone)
    assert r.status_code == 409 and "archived" in r.json()["detail"], r.text


def test_subscriptions_never_cross_tenants(world):
    mine, theirs = Bot(world), Bot(world, "mallory")
    sub = mine.create().json()
    assert theirs.get(API).json()["items"] == []
    for method, url, body in [("GET", f"{API}/{sub['id']}", None), ("GET", f"{API}/{sub['id']}/deliveries", None),
                              ("PATCH", f"{API}/{sub['id']}", {"enabled": False}), ("DELETE", f"{API}/{sub['id']}", None)]:
        assert theirs.request(method, url, body).status_code == 404, (method, url)
    # Neither side of another tenant can be named.
    assert theirs.create(conversation_id=mine.conversation_id).status_code == 404
    assert theirs.create(source={"workflow_id": mine.workflow_id}).status_code == 404
    assert theirs.create(source={"schedule_id": mine.schedule()}).status_code == 404
    assert mine.get(f"{API}/{sub['id']}").status_code == 200


def _use(world, engine) -> None:
    import dataclasses

    from eap_api.deps import iam_of

    world.app.state.iam = dataclasses.replace(iam_of(world.app), policy=engine)


@pytest.mark.parametrize(
    ("denied", "status"),
    [
        ((("run", "agent"),), 403),
        ((("read", "agent"), ("run", "agent")), 404),
        ((("read", "workflow"),), 404),
        ((("read", "schedule"),), 404),
    ],
)
def test_creating_needs_run_on_the_agent_and_read_on_the_source(world, denied, status):
    bot = Bot(world)
    source = {"schedule_id": bot.schedule()} if denied[0][1] == "schedule" else {"workflow_id": bot.workflow_id}
    _use(world, Deny(*denied))
    assert bot.create(source=source).status_code == status
    assert RunSubscriptionStore(world.app.state.database_engine).list(bot.tenant) == []


def test_changing_needs_run_on_the_agent_and_enabling_makes_the_caller_the_creator(world):
    bot = Bot(world)
    sub = bot.create(enabled=False).json()
    _use(world, Deny(("run", "agent")))
    assert bot.get(f"{API}/{sub['id']}").status_code == 200  # reading needs read only
    assert bot.request("PATCH", f"{API}/{sub['id']}", {"enabled": True}).status_code == 403
    assert bot.request("DELETE", f"{API}/{sub['id']}").status_code == 403
    _use(world, Deny(("read", "workflow")))
    assert bot.get(f"{API}/{sub['id']}").status_code == 404
    _use(world, AllowAll())
    bob = {"Authorization": bot.h["Authorization"].replace("alice", "bob")}
    enabled = bot.request("PATCH", f"{API}/{sub['id']}", {"enabled": True}, headers=bob)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["created_by"] == "user:bob"


def test_mcp_tools_manage_subscriptions_with_the_keys_limits(world):
    bot = Bot(world)
    manage = world.make_key(bot.h, scopes=["agui:run", "manage"])
    read = world.make_key(bot.h)
    args = {"conversation_id": bot.conversation_id, "workflow_id": bot.workflow_id, "on": ["failed"]}
    denied = world.call(read, "run.subscription.create", args)
    assert denied.is_error and denied.error["code"] == "scope_required"
    created = world.call(manage, "run.subscription.create", args)
    assert not created.is_error, created.data
    sub = created.data
    assert sub["on"] == ["failed"] and sub["created_by"].startswith("api_key:")
    row = RunSubscriptionStore(world.app.state.database_engine).get(bot.tenant, sub["id"])
    assert row["creator_key_id"] is not None and row["creator_kind"] == "api_key"
    assert [i["id"] for i in world.call(read, "run.subscription.list").data["items"]] == [sub["id"]]
    assert world.call(read, "run.subscription.get", {"subscription_id": sub["id"]}).data["id"] == sub["id"]
    assert world.call(read, "run.subscription.deliveries", {"subscription_id": sub["id"]}).data == {"items": []}
    # A key restricted to another agent neither sees nor changes it.
    elsewhere = world.publish_agent(bot.h)
    restricted = world.make_key(bot.h, scopes=["agui:run", "manage"], agent_ids=[elsewhere], workflow_ids=[])
    assert world.call(restricted, "run.subscription.list").data["items"] == []
    assert world.call(restricted, "run.subscription.delete", {"subscription_id": sub["id"]}).is_error
    other = Bot(world, "mallory")
    foreign = world.make_key(other.h, scopes=["agui:run", "manage"])
    assert world.call(foreign, "run.subscription.get", {"subscription_id": sub["id"]}).error["code"] == "not_found"
    changed = world.call(manage, "run.subscription.update", {"subscription_id": sub["id"], "enabled": False})
    assert changed.data["enabled"] is False
    assert world.call(manage, "run.subscription.delete", {"subscription_id": sub["id"]}).data == {"deleted": True}
    assert world.call(read, "run.subscription.list").data["items"] == []
