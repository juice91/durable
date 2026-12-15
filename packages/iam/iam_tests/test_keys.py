"""What an API key, and a run a key started, may do before and beside the engine (eap_iam.keys). Pure."""

import pytest
from eap_iam import (
    ARCHITECT_SCOPE,
    TENANT_KEY_ACTIONS,
    Principal,
    ResourceRef,
    acting_key,
    key_principal,
    key_scope_allows,
    permits,
)


def key(*scopes, **kw) -> Principal:
    return key_principal(
        tenant_id="t", key_id="k1", provider="x", scopes=scopes, agent_ids=kw.pop("agent_ids", None), workflow_ids=None, **kw
    )


def test_only_the_named_scopes_publish_or_approve_for_a_tenant_key():
    named = {"publish", ARCHITECT_SCOPE}
    for scope, actions in TENANT_KEY_ACTIONS.items():
        verbs = {action for action, _ in actions}
        assert ("publish" in verbs) == (scope in named), scope
        assert ("approve" in verbs) == (scope in {"approvals:own", ARCHITECT_SCOPE}), scope
        assert not verbs & {"grant_use", "manage_connections", "manage_members", "manage_settings", "revoke"}, scope
        assert not {("create", "secret"), ("create", "mcp_server"), ("create", "api_key")} & actions, scope


@pytest.mark.parametrize("roles,kept", [
    (("viewer",), {"mcp"}), (("editor",), {"mcp", "manage", "publish"}), ((), {"mcp", "manage", "publish", "otlp"}),
])
def test_a_personal_keys_scopes_are_capped_by_its_owners_roles(roles, kept):
    assert key("mcp", "manage", "publish", "otlp", owner="u", roles=roles).scopes == kept


def test_a_personal_key_never_approves_without_the_scope():
    assert not key_scope_allows(key("manage", owner="u"), "approve", "agent")
    assert key_scope_allows(key("approvals:own", owner="u"), "approve", "agent")


def test_a_keys_run_carries_the_keys_constraints():
    run = key("manage", agent_ids=("a1",)).model_copy(
        update={"kind": "run", "subject": "architect-run:r", "extra": {"key_id": "k1"}}
    )
    assert acting_key(run) == "k1"
    assert permits(run, "read", ResourceRef("agent", "a1", "t"))
    assert not permits(run, "read", ResourceRef("agent", "a2", "t"))
    person = Principal(tenant_id="t", kind="run", subject="r", provider="x", on_behalf_of="u")
    assert acting_key(person) is None and permits(person, "read", ResourceRef("agent", "a2", "t"))


def _store(store_id: str) -> ResourceRef:
    return ResourceRef("memory_store", store_id, "t")


def test_a_key_with_a_memory_store_allowlist_reaches_only_those_stores():
    listed = key("mcp", memory_store_ids=("s1",))
    assert permits(listed, "read", _store("s1"))
    assert not permits(listed, "read", _store("s2"))
    # Restricted on one dimension is restricted on all of them (fail closed).
    assert not permits(listed, "read", ResourceRef("agent", "a1", "t"))
    assert not permits(listed, "read", ResourceRef("workflow", "w1", "t"))
    assert not permits(key("mcp", agent_ids=("a1",)), "read", _store("s1"))
    assert not permits(listed, "create", ResourceRef("memory_store", None, "t"))
    assert permits(key("mcp"), "read", _store("s2"))
    run = listed.model_copy(update={"kind": "run", "subject": "architect-run:r", "extra": {"key_id": "k1"}})
    assert permits(run, "read", _store("s1")) and not permits(run, "read", _store("s2"))


def test_a_tenant_keys_read_scope_covers_memory_stores_and_nothing_changes_them():
    for scope in ("mcp", "manage"):
        assert key_scope_allows(key(scope), "read", "memory_store")
    for scope, actions in TENANT_KEY_ACTIONS.items():
        assert {verb for verb, kind in actions if kind == "memory_store"} <= {"read"}, scope
    assert not key_scope_allows(key("agui:run"), "read", "memory_store")


def test_the_architect_scope_designs_and_decides_cards_and_nothing_else():
    held = key("mcp", ARCHITECT_SCOPE)
    for kind in ("agent", "workflow"):
        for verb in ("create", "edit", "approve", "publish", "archive"):
            assert key_scope_allows(held, verb, kind), (verb, kind)
    assert key_scope_allows(held, "run", "agent")  # the Architect chat
    assert key_scope_allows(held, "run", "workflow")  # a schedule card's right
    assert key_scope_allows(held, "read", "workflow")
    # `workflow.schedule.set`, which its Architect may call after a card: create and change, never delete or share.
    assert key_scope_allows(held, "create", "schedule") and key_scope_allows(held, "edit", "schedule")
    for verb, kind in (
        ("create", "secret"), ("create", "mcp_server"), ("create", "api_key"), ("create", "knowledge_base"),
        ("archive", "schedule"), ("publish", "schedule"), ("write", "tenant"), ("manage_settings", "tenant"), ("manage_members", "tenant"),
        ("grant_use", "agent"), ("revoke", "agent"), ("run", "knowledge_base"),
    ):
        assert not key_scope_allows(held, verb, kind), (verb, kind)


def test_the_architect_scope_alone_reads_no_memory_or_mcp_servers():
    held = key(ARCHITECT_SCOPE)
    assert not key_scope_allows(held, "read", "memory_store")
    assert not key_scope_allows(held, "read", "mcp_server")
