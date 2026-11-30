"""What an API key, and a run a key started, may do before and beside the engine (eap_iam.keys). Pure."""

import pytest
from eap_iam import TENANT_KEY_ACTIONS, Principal, ResourceRef, acting_key, key_principal, key_scope_allows, permits


def key(*scopes, **kw) -> Principal:
    return key_principal(
        tenant_id="t", key_id="k1", provider="x", scopes=scopes, agent_ids=kw.pop("agent_ids", None), workflow_ids=None, **kw
    )


def test_only_the_named_scopes_publish_or_approve_for_a_tenant_key():
    for scope, actions in TENANT_KEY_ACTIONS.items():
        verbs = {action for action, _ in actions}
        assert ("publish" in verbs) == (scope == "publish"), scope
        assert ("approve" in verbs) == (scope == "approvals:own"), scope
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
