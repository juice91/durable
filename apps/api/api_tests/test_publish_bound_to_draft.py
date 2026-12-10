"""The control plane's publish tools hold a publish to the draft an approval card showed (gap G1): `approved_draft_hash`
is the hash of that draft, and a draft edited since is refused with `changed_since_approval`, nothing published."""

from __future__ import annotations

from eap_run_store.definitions import binding_hash

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_mcp_control_manage import SPEC, manage_key

pytestmark = requires_pg


def draft_of(world, headers, kind: str, definition_id: str):
    with world.rest() as c:
        return c.get(f"/{kind}/{definition_id}", headers=headers).json()["draft_spec"]


def test_an_agent_publish_holds_to_the_draft_the_card_showed(world):
    _, h = world.tenant_of()
    key = manage_key(world, h)
    agent_id = world.call(key, "agent.save_draft", {"spec": SPEC}).data["id"]
    shown = binding_hash(draft_of(world, h, "agents", agent_id))

    world.call(key, "agent.save_draft", {"agent_id": agent_id, "spec": {**SPEC, "instructions": "Changed after the card."}})
    refused = world.call(key, "agent.publish", {"agent_id": agent_id, "approved_draft_hash": shown})
    assert refused.is_error and refused.error["code"] == "changed_since_approval", refused.data
    assert "after the approval card was shown" in refused.error["message"]
    with world.rest() as c:
        assert c.get(f"/agents/{agent_id}/versions", headers=h).json() == []

    now = binding_hash(draft_of(world, h, "agents", agent_id))
    published = world.call(key, "agent.publish", {"agent_id": agent_id, "approved_draft_hash": now})
    assert not published.is_error and published.data["version"] == 1, published.data


def test_a_publish_without_a_card_is_as_it_was(world):
    """A client that sends no hash (Studio, an external agent) publishes the draft as it is."""
    _, h = world.tenant_of()
    key = manage_key(world, h)
    agent_id = world.call(key, "agent.save_draft", {"spec": SPEC}).data["id"]
    assert world.call(key, "agent.publish", {"agent_id": agent_id}).data["version"] == 1


def test_a_workflow_publish_holds_to_the_draft_the_card_showed(world):
    _, h = world.tenant_of()
    key = manage_key(world, h)
    agent_id = world.publish_agent(h)
    spec = {"name": "Flow", "start": "ask", "input_schema": {"type": "object"},
            "steps": [{"id": "ask", "type": "agent", "agent_id": agent_id, "input": {"p": "x"}}]}
    wid = world.call(key, "workflow.save_draft", {"spec": spec}).data["id"]
    shown = binding_hash(draft_of(world, h, "workflows", wid))

    changed = {**spec, "steps": [{"id": "ask", "type": "agent", "agent_id": agent_id, "input": {"p": "edited"}}]}
    assert not world.call(key, "workflow.save_draft", {"workflow_id": wid, "spec": changed}).is_error
    refused = world.call(key, "workflow.publish", {"workflow_id": wid, "approved_draft_hash": shown})
    assert refused.is_error and refused.error["code"] == "changed_since_approval", refused.data
    with world.rest() as c:
        assert c.get(f"/workflows/{wid}/versions", headers=h).json() == []

    now = binding_hash(draft_of(world, h, "workflows", wid))
    published = world.call(key, "workflow.publish", {"workflow_id": wid, "approved_draft_hash": now})
    assert not published.is_error and published.data["version"] == 1, published.data
