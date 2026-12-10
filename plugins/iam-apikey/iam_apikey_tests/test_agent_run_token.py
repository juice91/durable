"""The run token for workflow management (`ACTION_AGENT_WORKFLOWS`): only a live run with the capability, acting for the
person who started the run at the top of its chain, and only for that action. A fake supervision store: no database."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from eap_iam import ACTION_AGENT_WORKFLOWS, ACTION_MCP_READ, AuthError, RequestView
from eap_run_store import ManagingRun, RootActor
from eap_run_store.run_tokens import mint_run_token, signing_key

from eap_iam_apikey import provider as module

SECRET = "obviously-fake-platform-key"
RUN = str(uuid.uuid4())


def managing(
    tools=("workflows.manage",), *, started_by="user", principal="user:ann", on_behalf_of="ann", key_id=None
) -> ManagingRun:
    root = RootActor("root", "agent", started_by, principal, on_behalf_of, ("editor",))
    return ManagingRun(RUN, "agent-1", {"tools": list(tools)}, False, root, key_id)


class Source:
    configured = True

    async def roles_of(self, tenant_id, subject):
        return frozenset({"editor"}) if subject == "ann" else frozenset()


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setenv("EAP_SECRETS_KEY", SECRET)

    def run(found: ManagingRun | None, action: str = ACTION_AGENT_WORKFLOWS, token: str | None = None, keys=None):
        class Store:
            def __init__(self, engine):
                pass

            def managing_run(self, tenant_id, run_id):
                assert (tenant_id, run_id) == ("t1", RUN)
                return found

        monkeypatch.setattr(module, "AgentSupervisionStore", Store)
        bearer = token or mint_run_token(signing_key(SECRET), "t1", RUN)
        view = RequestView(headers={"authorization": f"Bearer {bearer}"}, accepts=frozenset({"run"}), action=action)
        return asyncio.run(module.ApiKeyIdentityProvider(keys, None, {}, Source()).authenticate(view))

    return run


def test_a_live_run_with_the_capability_acts_for_its_roots_person(ask):
    principal = ask(managing())
    assert (principal.kind, principal.subject, principal.on_behalf_of) == ("run", f"agent-run:{RUN}", "ann")
    assert principal.roles == {"editor"} and principal.extra["run_id"] == RUN and principal.scopes == frozenset()


def test_a_run_nobody_started_has_no_person(ask):
    principal = ask(managing(started_by="service", principal="service:sched", on_behalf_of=None))
    assert principal.on_behalf_of is None and principal.roles == frozenset()


@pytest.mark.parametrize("found", [None, managing(tools=("clock.now",))])
def test_an_ended_run_or_one_without_the_capability_is_refused(ask, found):
    with pytest.raises(AuthError) as exc:
        ask(found)
    assert exc.value.status == 401


def test_a_forged_token_is_refused(ask):
    with pytest.raises(AuthError):
        ask(managing(), token=mint_run_token(signing_key("another-key"), "t1", RUN))


class Keys:
    def __init__(self, record):
        self.record = record

    def get(self, tenant_id, key_id):
        return self.record


def key_record(**kw):
    fields = {"id": "k1", "scopes": ("manage",), "agent_ids": None, "workflow_ids": ("w1",), "memory_store_ids": ("m1",),
              "owner_subject": None, "created_by": "ann", "revoked_at": None, "expires_at": None}
    return SimpleNamespace(**{**fields, **kw})


def test_a_key_started_run_acts_with_the_keys_rights_never_its_creators(ask):
    found = managing(started_by="api_key", principal="api_key:k1", on_behalf_of="ann", key_id="k1")
    principal = ask(found, keys=Keys(key_record()))
    assert (principal.kind, principal.subject) == ("run", f"agent-run:{RUN}")
    assert principal.on_behalf_of is None and principal.roles == frozenset()  # ann made the key and lends it nothing
    assert principal.scopes == {"manage"} and principal.workflow_ids == ("w1",)
    assert principal.memory_store_ids == ("m1",)
    assert principal.extra == {"key_id": "k1", "run_id": RUN}


@pytest.mark.parametrize("record", [None, key_record(revoked_at="2026-01-01")])
def test_a_run_of_a_missing_or_revoked_key_is_refused(ask, record):
    with pytest.raises(AuthError) as exc:
        ask(managing(key_id="k1"), keys=Keys(record))
    assert exc.value.status == 401


def test_another_action_takes_the_architects_path_which_refuses_this_run(ask, monkeypatch):
    monkeypatch.setattr(module.ApiKeyIdentityProvider, "_architect_run", lambda self, credential: None)
    with pytest.raises(AuthError):
        ask(managing(), action=ACTION_MCP_READ)


# ------------------------------------------------------------------------------ agent.operations (operation cards)


def test_the_run_token_is_accepted_for_agent_operations_only(ask):
    from eap_iam import ACTION_AGENT_OPERATIONS

    proposer = managing(tools=("operations.propose",))
    principal = ask(proposer, action=ACTION_AGENT_OPERATIONS)
    assert (principal.kind, principal.subject, principal.on_behalf_of) == ("run", f"agent-run:{RUN}", "ann")
    assert principal.roles == {"editor"} and principal.extra["run_id"] == RUN
    # The capability is its own: workflow management does not open it, and it does not open workflow management.
    with pytest.raises(AuthError) as exc:
        ask(managing(tools=("workflows.manage",)), action=ACTION_AGENT_OPERATIONS)
    assert exc.value.status == 401
    with pytest.raises(AuthError):
        ask(proposer, action=ACTION_AGENT_WORKFLOWS)
    both = managing(tools=("workflows.manage", "operations.propose"))
    assert ask(both, action=ACTION_AGENT_OPERATIONS) and ask(both, action=ACTION_AGENT_WORKFLOWS)


def test_agent_operations_refuses_an_ended_run_a_forged_token_and_follows_a_keys_rights(ask):
    from eap_iam import ACTION_AGENT_OPERATIONS

    with pytest.raises(AuthError):
        ask(None, action=ACTION_AGENT_OPERATIONS)
    with pytest.raises(AuthError):
        ask(managing(tools=("operations.propose",)), action=ACTION_AGENT_OPERATIONS,
            token=mint_run_token(signing_key("another-key"), "t1", RUN))
    found = managing(tools=("operations.propose",), started_by="api_key", principal="api_key:k1", on_behalf_of="ann", key_id="k1")
    principal = ask(found, action=ACTION_AGENT_OPERATIONS, keys=Keys(key_record()))
    assert principal.on_behalf_of is None and principal.scopes == {"manage"}
