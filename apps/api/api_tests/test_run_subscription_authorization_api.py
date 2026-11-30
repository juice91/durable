"""The check the worker makes before each delivery (`POST /api/v1/internal/run-subscriptions/authorization`): the
creator's CURRENT membership and the policy engine's answer for it. Real API and Postgres; the policy engine is the
shipped OpenFGA model (in memory) and the membership source a table."""

from __future__ import annotations

import dataclasses
import time
import uuid
from datetime import datetime

import pytest
from eap_iam import PolicyUnavailable

from eap_api.deps import iam_of
from eap_run_store import ApiKeyStore, RunSubscriptionStore
from eap_run_store.run_tokens import (
    mint_run_token,
    mint_subscription_token,
    signing_key,
    subscription_signing_key,
)

from .conftest import get_auth_header
from .iam_model_engine import AllowAll, ModelServer
from .mcp_control_helpers import secrets_key  # noqa: F401 - fixture
from .run_helpers import requires_pg
from .test_run_subscriptions_api import API, Bot, Deny, world  # noqa: F401 - fixture

pytestmark = requires_pg
URL = "/internal/run-subscriptions/authorization"


class Members:
    """A membership source: subject -> current roles."""

    name, mutable, configured = "table", False, True

    def __init__(self, **roles: str) -> None:
        self.roles = {k: {v} for k, v in roles.items()}
        self.down = False

    async def roles_of(self, tenant_id: str, subject: str) -> frozenset[str]:
        if self.down:
            raise RuntimeError("the identity provider is down")
        return frozenset(self.roles.get(subject, ()))


class Setup:
    """alice, an editor who owns neither, subscribes an admin's agent conversation to that admin's workflow, under the
    real model."""

    def __init__(self, world, key: str) -> None:
        self.world, self.key = world, key
        server = ModelServer()
        table = server.policy()
        table.roles = {"owner": frozenset({"admin"}), "alice": frozenset({"editor"})}  # what their sign-ins claim
        self.members = Members(owner="admin", alice="editor")
        self.use(policy=table, membership=self.members)
        self.bot = Bot(world, "owner")
        self.alice = get_auth_header(self.bot.tenant, "alice")
        created = self.bot.post(API, self.bot.body(), headers=self.alice)
        assert created.status_code == 201, created.text
        self.sub = created.json()
        # From here the engine sees only the roles the check puts on the principal.
        self.engine = table.engine
        self.use(policy=self.engine)

    def use(self, **parts) -> None:
        self.world.app.state.iam = dataclasses.replace(iam_of(self.world.app), **parts)

    def token(self, tenant: str | None = None, subscription: str | None = None, **over) -> str:
        return mint_subscription_token(
            subscription_signing_key(self.key), tenant or self.bot.tenant, subscription or self.sub["id"], **over
        )

    def ask(self, token: str | None = None):
        headers = {} if token == "" else {"Authorization": f"Bearer {token or self.token()}"}
        with self.world.rest() as c:
            return c.post(URL, headers=headers)

    def verdict(self) -> dict:
        r = self.ask()
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
def setup(world, secrets_key):  # noqa: F811
    return Setup(world, secrets_key)


def test_a_member_who_still_may_is_allowed_with_the_current_roles(setup):
    answer = setup.verdict()
    row = RunSubscriptionStore(setup.world.app.state.database_engine).get(setup.bot.tenant, setup.sub["id"])
    assert answer["allowed"] is True and answer["reason"] is None and answer["roles"] == ["editor"]
    assert datetime.fromisoformat(answer["updated_at"]) == row["updated_at"]
    setup.members.roles["alice"] = {"admin"}
    assert setup.verdict()["roles"] == ["admin"]  # asked each time, nothing recorded or cached


def test_a_removed_creator_is_refused(setup):
    del setup.members.roles["alice"]
    answer = setup.verdict()
    assert answer["allowed"] is False and answer["reason"] == "creator_removed"


def test_a_creator_downgraded_below_running_the_agent_is_refused(setup):
    setup.members.roles["alice"] = {"viewer"}
    answer = setup.verdict()
    assert answer["allowed"] is False and answer["reason"] == "forbidden"


@pytest.mark.parametrize("denied", [("run", "agent"), ("read", "workflow"), ("read", "schedule")])
def test_each_right_the_subscription_needs_is_asked_for(world, secrets_key, denied):  # noqa: F811
    setup = Setup(world, secrets_key)
    setup.use(policy=AllowAll())
    scheduled = setup.bot.create(source={"schedule_id": setup.bot.schedule()}).json()
    setup.use(policy=Deny(denied))
    answer = setup.ask(setup.token(subscription=scheduled["id"])).json()
    assert (answer["allowed"], answer["reason"]) == (False, "forbidden")


class _Down(AllowAll):
    async def check(self, principal, action, resource):
        raise PolicyUnavailable("check: 503")


class _Broken(AllowAll):
    async def check(self, principal, action, resource):
        raise RuntimeError("an engine bug")


@pytest.mark.parametrize("failure", ["policy", "engine_bug", "membership", "membership_unconfigured"])
def test_a_check_that_cannot_be_answered_is_unavailable_never_allowed(setup, failure):
    if failure == "policy":
        setup.use(policy=_Down())
    elif failure == "engine_bug":
        setup.use(policy=_Broken())
    elif failure == "membership":
        setup.members.down = True
    else:
        setup.members.configured = False
    r = setup.ask()
    assert r.status_code == 503 and r.json()["code"] == "authorization_unavailable", r.text
    assert "allowed" not in r.json()


def test_without_a_membership_source_the_engine_decides_on_no_roles(setup):
    setup.use(membership=None)
    assert setup.verdict() == setup.verdict() | {"allowed": False, "reason": "forbidden", "roles": []}
    setup.use(policy=AllowAll())  # the transitional engine: every user is allowed, as everywhere else
    assert setup.verdict()["allowed"] is True


def test_a_key_creator_is_checked_too(setup):
    setup.use(policy=AllowAll(), membership=None)
    manage = setup.world.make_key(setup.bot.h, scopes=["agui:run", "manage"])
    made = setup.world.call(manage, "run.subscription.create", {
        "conversation_id": setup.bot.conversation(setup.bot.agent_id), "workflow_id": setup.bot.workflow_id,
    }).data
    token = setup.token(subscription=made["id"])
    assert setup.ask(token).json()["allowed"] is True
    store = ApiKeyStore(setup.world.app.state.database_engine)
    store.revoke(setup.bot.tenant, made["created_by"].removeprefix("api_key:"))
    assert setup.ask(token).json()["reason"] == "creator_revoked"


def test_only_a_current_subscription_token_of_the_tenant_is_accepted(setup):
    key = setup.key
    for bad in (
        "", "nonsense", "eapsub.é.é",
        mint_run_token(signing_key(key), setup.bot.tenant, setup.sub["id"]),  # another credential's domain
        mint_subscription_token(subscription_signing_key("another key"), setup.bot.tenant, setup.sub["id"]),
        setup.token(now=time.time() - 3600),
    ):
        r = setup.ask(bad) if bad.isascii() else None
        assert r is None or r.status_code == 401, (bad, r.status_code, r.text)
    assert setup.ask(setup.bot.h["Authorization"].split(" ", 1)[1]).status_code == 401  # a person's bearer
    assert setup.ask(setup.token(tenant="t_other")).status_code == 404
    assert setup.ask(setup.token(subscription=str(uuid.uuid4()))).status_code == 404
