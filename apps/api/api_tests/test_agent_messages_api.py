"""Messages between a supervising run and its background children over the API (docs/agents/communication.md): a run's
history over REST and the MCP control endpoint, and the check the worker makes before a message wakes a run."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam import Decision

from eap_api.deps import iam_of
from eap_run_store import AgentMessageStore, EventLog, RunActor, RunStore
from eap_run_store.run_tokens import (
    message_signing_key,
    mint_message_token,
    mint_subscription_token,
    subscription_signing_key,
)
from eap_schemas.run_subscriptions import child_subscription_id

from .iam_model_engine import AllowAll
from .mcp_control_helpers import _serve, secrets_key  # noqa: F401 - fixture
from .run_helpers import requires_pg
from .test_run_subscription_authorization_api import Members
from .test_run_subscriptions_api import Deny

pytestmark = requires_pg
URL = "/internal/agent-messages/authorization"
SPEC = {"name": "Boss", "instructions": "x", "model": {"provider": "test", "name": "echo"}}
ALICE = RunActor(kind="user", subject="alice", on_behalf_of="alice", roles=("editor",))


@pytest.fixture
def world():
    gen = _serve()
    found = next(gen)
    yield found
    engine = found.app.state.database_engine
    for tenant in found.tenants:
        with engine.begin() as conn:
            delete_tenant_rows(conn, tenant, "agent_messages", "agent_links", "audit_log")
    next(gen, None)


class Pair:
    """A supervisor's run of alice's, a background child of it, and one message sent to the child."""

    def __init__(self, world, actor: RunActor = ALICE) -> None:
        self.world = world
        self.tenant, self.h = world.tenant_of("alice")
        self.agent_id = world.publish_agent(self.h)
        engine = world.app.state.database_engine
        self.runs, self.store = RunStore(engine), AgentMessageStore(engine)
        parent, child = uuid.uuid4(), uuid.uuid4()
        self.runs.create_run(self.tenant, uuid.UUID(self.agent_id), 1, "supervise", parent, actor=actor)
        self.runs.create_child_agent_run(self.tenant, self.agent_id, 1, "task", child, parent, "call_1")
        self.store.link_child(self.tenant, str(parent), str(child), self.agent_id)
        self.parent, self.child = str(parent), str(child)
        sent = self.store.send(
            self.tenant, sender_run_id=self.parent, tool_call_id="c1", child_run_id=self.child, body="hello"
        )
        self.message_id = sent["message_id"]

    def get(self, url: str, headers=None):
        with self.world.rest() as c:
            return c.get(url, headers=headers or self.h)

    def use(self, **parts) -> None:
        self.world.app.state.iam = dataclasses.replace(iam_of(self.world.app), **parts)

    def ask(self, token: str | None):
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        with self.world.rest() as c:
            return c.post(URL, headers=headers)

    def token(self, key: str, **over) -> str:
        values = {"tenant": self.tenant, "message": self.message_id} | over
        return mint_message_token(message_signing_key(key), values["tenant"], values["message"])


def test_both_runs_show_the_message_and_another_tenant_sees_neither(world):
    pair = Pair(world)
    for run_id in (pair.parent, pair.child):
        r = pair.get(f"/runs/{run_id}/messages")
        assert r.status_code == 200, r.text
        (item,) = r.json()["items"]
        assert item["id"] == pair.message_id and item["body"] == "hello" and item["state"] == "queued"
        assert item["sender_run_id"] == pair.parent and item["child_run_id"] == pair.child
        assert (item["kind"], item["direction"]) == ("send", "to_child")
    _, other = world.tenant_of("mallory")
    assert pair.get(f"/runs/{pair.parent}/messages", headers=other).status_code == 404
    assert pair.get(f"/runs/{uuid.uuid4()}/messages").status_code == 404


def test_reading_needs_read_on_the_runs_agent(world):
    pair = Pair(world)
    pair.use(policy=Deny(("read", "agent")))
    assert pair.get(f"/runs/{pair.parent}/messages").status_code == 404


def test_the_mcp_tool_returns_the_history(world):
    pair = Pair(world)
    key = world.make_key(pair.h)
    reply = world.call(key, "run.messages", {"run_id": pair.child})
    assert not reply.is_error, reply.data
    assert [i["id"] for i in reply.data["items"]] == [pair.message_id]
    missing = world.call(key, "run.messages", {"run_id": str(uuid.uuid4())})
    assert missing.is_error and missing.error["code"] == "not_found"


def test_the_senders_current_rights_decide(world, secrets_key):  # noqa: F811
    pair = Pair(world)
    members = Members(alice="editor")
    pair.use(policy=AllowAll(), membership=members)
    answer = pair.ask(pair.token(secrets_key))
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"allowed": True, "reason": None, "roles": ["editor"]}
    pair.use(policy=Deny(("run", "agent")))
    assert pair.ask(pair.token(secrets_key)).json()["reason"] == "forbidden"
    del members.roles["alice"]
    assert pair.ask(pair.token(secrets_key)).json()["reason"] == "creator_removed"
    members.down = True
    assert pair.ask(pair.token(secrets_key)).status_code == 503


def test_a_revoked_key_wakes_nothing(world, secrets_key):  # noqa: F811
    pair = Pair(world, actor=RunActor(kind="api_key", subject="no-such-key", key_id=str(uuid.uuid4())))
    pair.use(policy=AllowAll(), membership=None)
    assert pair.ask(pair.token(secrets_key)).json()["reason"] == "creator_revoked"


def test_only_the_workers_message_token_is_taken(world, secrets_key):  # noqa: F811
    pair = Pair(world)
    subscription = mint_subscription_token(subscription_signing_key(secrets_key), pair.tenant, pair.message_id)
    for token in (None, "nonsense", subscription, pair.token("another-secret")):
        assert pair.ask(token).status_code == 401, token
    with world.rest() as c:  # a person's bearer is not it
        assert c.post(URL, headers=pair.h).status_code == 401
    assert pair.ask(pair.token(secrets_key, message=str(uuid.uuid4()))).status_code == 404
    assert pair.ask(pair.token(secrets_key, tenant="t_other")).status_code == 404


def test_a_background_child_can_be_stopped_on_its_own_and_then_takes_no_messages(world):
    pair = Pair(world)
    waited = uuid.uuid4()
    pair.runs.create_child_agent_run(pair.tenant, pair.agent_id, 1, "task", waited, uuid.UUID(pair.parent), "call_2")
    with world.rest() as c:
        refused = c.post(f"/runs/{waited}/cancel", headers=pair.h)
        stopped = c.post(f"/runs/{pair.child}/cancel", headers=pair.h)
    assert refused.status_code == 409 and refused.json()["code"] == "cancel_not_supported", refused.text
    assert stopped.status_code == 202, stopped.text
    assert stopped.json()["cancelled"] is True
    assert pair.store.send(
        pair.tenant, sender_run_id=pair.parent, tool_call_id="late", child_run_id=pair.child, body="hi"
    )["code"] == "agent_message_child_cancelled"


def test_a_childs_subscription_is_the_platforms_and_its_check_reads_the_childs_agent(world, secrets_key):  # noqa: F811
    tenant, headers = world.tenant_of("alice")
    boss, helper = world.publish_agent(headers), world.publish_agent(headers, {**SPEC, "name": "Helper"})
    engine = world.app.state.database_engine
    runs, store = RunStore(engine), AgentMessageStore(engine)
    conversation = runs.create_conversation(tenant, boss)[0]["id"]
    parent, child = uuid.uuid4(), uuid.uuid4()
    runs.create_turn(tenant, conversation, 1, "supervise", parent, actor=ALICE)
    runs.create_child_agent_run(tenant, helper, 1, "task", child, parent, "call_1")
    store.link_child(tenant, str(parent), str(child), helper)
    sub = str(child_subscription_id(child))
    with world.rest() as c:
        assert c.get("/run-subscriptions", headers=headers).json() == {"items": []}
        assert c.get(f"/run-subscriptions/{sub}", headers=headers).status_code == 404
        assert c.delete(f"/run-subscriptions/{sub}", headers=headers).status_code == 404
    token = mint_subscription_token(subscription_signing_key(secrets_key), tenant, sub)

    def ask(policy):
        world.app.state.iam = dataclasses.replace(iam_of(world.app), policy=policy, membership=None)
        with world.rest() as c:
            return c.post("/internal/run-subscriptions/authorization",
                          headers={"Authorization": f"Bearer {token}"}).json()

    assert ask(AllowAll())["allowed"] is True
    for denied in (("run", "agent"), ("read", "agent")):
        assert ask(Deny(denied))["reason"] == "forbidden", denied


def _asking_pair(world) -> Pair:
    """A pair whose child asked a question that went to a person, with its approval card open."""
    pair = Pair(world)
    pair.runs.mark_running(pair.tenant, uuid.UUID(pair.child))  # a run that asks is running
    pair.store.ask(
        pair.tenant, run_id=pair.child, tool_call_id="q1", question="May I?", needs_person=True,
        reply_timeout=timedelta(hours=1),
    )
    EventLog(world.app.state.database_engine).append_approval_waiting(
        pair.tenant, uuid.UUID(pair.child), "tool", "q1",
        {"tool_call_id": "q1", "tool_name": "ask_parent", "args": {"question": "May I?"},
         "deadline": datetime.now(timezone.utc) + timedelta(hours=1)},
    )
    return pair


def test_a_runs_background_children_over_rest(world):
    pair = _asking_pair(world)
    r = pair.get(f"/runs/{pair.parent}/children")
    assert r.status_code == 200, r.text
    (child,) = r.json()["items"]
    assert child["child_run_id"] == pair.child and child["kind"] == "agent" and child["active_run_id"] == pair.child
    assert child["status"] == "waiting_approval" and child["name"]
    assert [m["body"] for m in child["messages"]] == ["hello", "May I?"]
    assert child["question"]["route"] == "person" and child["question"]["approval_key"] == "q1"
    assert child["question"]["deadline"] and child["created_at"]
    assert pair.get(f"/runs/{pair.child}/children").json() == {"items": []}
    _, other = world.tenant_of("mallory")
    assert pair.get(f"/runs/{pair.parent}/children", headers=other).status_code == 404
    pair.use(policy=Deny(("read", "agent")))
    assert pair.get(f"/runs/{pair.parent}/children").status_code == 404


def test_an_ask_parent_card_in_the_inbox_says_who_asks_and_why(world):
    pair = _asking_pair(world)
    (item,) = pair.get("/approvals").json()["items"]
    assert item["tool_name"] == "ask_parent" and item["run_id"] == pair.child
    asked = item["asked_by"]
    assert asked["reason"] == "needs_person" and asked["task"] == "task"
    assert asked["child_run_id"] == pair.child and asked["child_agent_name"]
    assert asked["parent_run_id"] == pair.parent and asked["parent_agent_name"]
    single = pair.get(f"/approvals/{pair.child}/tool/q1").json()
    assert single["asked_by"] == asked


def test_the_cards_parent_is_left_out_for_someone_who_may_not_read_it(world):
    pair = Pair(world)
    other_agent = world.publish_agent(pair.h, {**SPEC, "name": "Other"})
    engine = world.app.state.database_engine
    parent, child = uuid.uuid4(), uuid.uuid4()
    pair.runs.create_run(pair.tenant, uuid.UUID(pair.agent_id), 1, "supervise", parent, actor=ALICE)
    pair.runs.create_child_agent_run(pair.tenant, other_agent, 1, "dig", child, parent, "c9")
    pair.store.link_child(pair.tenant, str(parent), str(child), other_agent)
    pair.store.ask(pair.tenant, run_id=str(child), tool_call_id="q9", question="?", needs_person=True,
                   reply_timeout=timedelta(hours=1))
    EventLog(engine).append_approval_waiting(
        pair.tenant, child, "tool", "q9",
        {"tool_call_id": "q9", "tool_name": "ask_parent", "args": {"question": "?"},
         "deadline": datetime.now(timezone.utc) + timedelta(hours=1)},
    )

    class NotTheBoss(AllowAll):
        async def check(self, principal, action, resource):
            return Decision(allowed=resource.id != pair.agent_id, reason="test")

    pair.use(policy=NotTheBoss())
    asked = pair.get(f"/approvals/{child}/tool/q9").json()["asked_by"]
    assert asked["child_agent_name"] == "Other" and asked["task"] == "dig"
    assert [asked[k] for k in ("parent_run_id", "parent_agent_id", "parent_agent_name")] == [None, None, None]
