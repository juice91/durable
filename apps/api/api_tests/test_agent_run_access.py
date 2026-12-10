"""`resolve_run_call`: who a live agent run acts as and whether it may change anything (docs/agents/supervision.md).
The one place `workflows__*` and `operations__*` decide it. DB-free: the supervision store and the policy engine are
stubs."""

from __future__ import annotations

import pytest
from eap_iam import Principal
from eap_run_store import ManagingRun
from eap_run_store.supervision import RootActor

from eap_api.services.access import Access
from eap_api.services.agent_run_access import RunCall, acting_user_id, resolve_run_call
from eap_api.services.errors import Forbidden

TENANT = "t1"


class Store:
    def __init__(self, run: ManagingRun | None) -> None:
        self.run = run
        self.asked: list[tuple[str, str]] = []

    def managing_run(self, tenant_id: str, run_id: str) -> ManagingRun | None:
        self.asked.append((tenant_id, run_id))
        return self.run


class Authz:
    """A policy engine that lets the principal `write` the tenant or not."""

    def __init__(self, may_write: bool = True) -> None:
        self.may_write = may_write

    async def require(self, principal, action, resource) -> None:
        if action == "write" and not self.may_write:
            raise Forbidden("may only read")


def managing(kind: str = "user", conversation_id: str | None = "conv-1") -> ManagingRun:
    return ManagingRun(
        run_id="run-1", agent_id="agent-1", spec={"tools": ["operations.propose"]}, is_draft=False,
        root=RootActor("run-1", kind, "user", "alice", "alice", None), conversation_id=conversation_id,
    )


def person(on_behalf_of: str | None = "alice") -> Principal:
    return Principal(tenant_id=TENANT, kind="run", subject="run-1", provider="run-token", on_behalf_of=on_behalf_of)


def key(scopes: frozenset[str], *, owner: str | None = None) -> Principal:
    extra = {"key_id": "k1"} | ({"owner": owner} if owner else {})
    return Principal(
        tenant_id=TENANT, kind="run", subject="run-1", provider="run-token", on_behalf_of=owner, scopes=scopes,
        extra=extra,
    )


def resolve(principal: Principal, *, run: ManagingRun | None = None, write: bool = True, may_write: bool = True,
            tool_call_id: str | None = "call-1") -> RunCall:
    store = Store(managing() if run is None else run)
    return resolve_run_call(Authz(may_write), store, principal, "run-1", tool_call_id, write=write)  # type: ignore[arg-type]


def refusal(principal: Principal, **kw) -> Forbidden:
    with pytest.raises(Forbidden) as caught:
        resolve(principal, **kw)
    return caught.value


# ---------------------------------------------------------------------------------------------- the refusals


def test_an_eval_changes_nothing():
    assert refusal(person(), run=managing(kind="eval")).code == "eval_run"
    assert resolve(person(), run=managing(kind="eval"), write=False).run.run_id == "run-1"


def test_a_run_nobody_started_changes_nothing():
    assert refusal(person(on_behalf_of=None)).code == "no_actor"
    assert resolve(person(on_behalf_of=None), write=False).run.run_id == "run-1"


def test_a_key_needs_manage_to_change_and_mcp_or_manage_to_read():
    assert refusal(key(frozenset({"mcp"}))).code == "scope_required"
    assert refusal(key(frozenset())).code == "scope_required"
    assert refusal(key(frozenset(), owner="alice"), write=False).code == "scope_required"
    assert resolve(key(frozenset({"manage"}))).run.run_id == "run-1"


def test_a_person_who_may_only_read_may_not_change():
    assert refusal(person(), may_write=False).code == "forbidden"
    assert resolve(person(), may_write=False, write=False).run.run_id == "run-1"


def test_an_ended_run_is_not_live():
    store = Store(None)
    with pytest.raises(Forbidden) as caught:
        resolve_run_call(Authz(), store, person(), "run-1", None, write=True)  # type: ignore[arg-type]
    assert caught.value.code == "run_not_live"
    assert store.asked == [(TENANT, "run-1")]


# ---------------------------------------------------------------------------------------------- the successes


def test_a_person_changes_with_their_own_rights():
    call = resolve(person())
    assert isinstance(call, RunCall)
    assert (call.tenant, call.tool_call_id, call.principal.on_behalf_of) == (TENANT, "call-1", "alice")
    assert isinstance(call.access, Access) and call.access.principal is call.principal
    assert call.run.conversation_id == "conv-1"
    assert acting_user_id(call.principal) == "alice"


def test_a_key_with_manage_acts_as_the_key():
    call = resolve(key(frozenset({"manage"})))
    assert acting_user_id(call.principal) == "apikey:k1"


def test_a_personal_key_acts_for_its_owner():
    call = resolve(key(frozenset({"manage"}), owner="bob"))
    assert acting_user_id(call.principal) == "bob"


def test_a_key_with_mcp_may_read():
    call = resolve(key(frozenset({"mcp"})), write=False)
    assert call.tool_call_id == "call-1"


def test_the_run_is_asked_for_once_when_the_caller_already_has_it():
    store = Store(managing())
    call = resolve_run_call(Authz(), store, person(), "run-1", None, write=True, run=managing())  # type: ignore[arg-type]
    assert store.asked == [] and call.tool_call_id is None
