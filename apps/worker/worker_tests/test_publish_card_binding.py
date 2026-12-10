"""A publish card binds to the drafts it showed (studio-operations-as-cards, gap G1), and a secret card says when
it replaces a secret (gap G4, the worker half).

The Architect's `publish_agent` and `publish_workflow` (with `publish_agents`) and the control tools `agent.publish` and
`workflow.publish` publish what the draft is when the approved call runs; the card must hold them to what it showed.
Fake values only."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from eap_db.testing import delete_tenant_rows
from eap_run_store.definitions import CHANGED_SINCE_APPROVAL, binding_hash, draft_binding
from eap_run_store.secrets import SecretStore
from eap_runtime import ToolRegistry
from eap_schemas.architect import AllowlistAgent, ArchitectWorkflowSpec
from eap_secrets import KEY_ENV, generate_key, load_keyring
from eap_worker import capabilities, card_binding
from eap_worker.architect_tools import (
    approval_preflight,
    publish_agent,
    publish_workflow,
    register_architect_tools,
    save_agent,
    save_workflow,
)
from eap_worker.platform_tools import register_platform_tools, secrets_request_card
from worker_tests.conftest import APP_DB_URL
from worker_tests.test_architect_gated_tools import versions
from worker_tests.test_architect_tools import agent_spec, allowlist

FAKE_VALUE = "FAKE-not-a-real-credential-0042"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def engine():
    eng = create_engine(APP_DB_URL)
    yield eng
    eng.dispose()


@pytest.fixture
def tenant(engine):
    tenant_id = f"t_{uuid.uuid4().hex[:10]}"
    yield tenant_id
    with engine.begin() as conn:
        delete_tenant_rows(
            conn, tenant_id, "workflow_schedules", "agent_versions", "agents", "workflow_versions", "workflows",
            "tenant_secrets",
        )


def card_of(engine, tenant: str, tool_id: str, **args: Any):
    """The preflight of a gated call, which is what the approval's begin step records as the card."""
    found = approval_preflight(engine, tenant, tool_id, args)
    assert found is not None and found.refusal is None, found
    return found


def workflow_with_agent(engine, tenant: str) -> None:
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    with engine.connect() as conn:
        row_id = conn.execute(text("SELECT id FROM agents WHERE tenant_id = :t"), {"t": tenant}).scalar_one()
    with_agent = allowlist(agents=(AllowlistAgent(id="helper", name="Helper", row_id=str(row_id)),))
    spec = ArchitectWorkflowSpec(name="Uses helper", id="uses-helper", steps=[
        {"kind": "agent", "id": "ask", "agent": "helper", "prompt": "{{input}}"}])
    run(save_workflow(engine, tenant, spec, allowlist=with_agent))


def plain_binding(engine, tenant: str) -> dict[str, str]:
    """The binding of the workflow's draft alone."""
    with engine.connect() as conn:
        workflow_id = str(conn.execute(text("SELECT id FROM workflows WHERE tenant_id = :t"), {"t": tenant}).scalar_one())
        return draft_binding(conn, tenant, "workflow", workflow_id)


# ------------------------------------------------------------------------------------- the Architect's agent publish


def test_an_agent_publish_card_records_the_draft_it_shows(engine, tenant):
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    card = card_of(engine, tenant, "architect.publish_agent", id="helper")
    (agent_id, shown) = next(iter(card.binding.items()))
    with engine.connect() as conn:
        draft = conn.execute(text("SELECT draft_spec FROM agents WHERE id = :i"), {"i": agent_id}).scalar_one()
    assert shown == binding_hash(draft) and len(card.binding) == 1


def test_an_unchanged_draft_publishes_under_its_card(engine, tenant):
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    card = card_of(engine, tenant, "architect.publish_agent", id="helper")
    done = run(publish_agent(engine, tenant, "helper", run_id="r-1", approved_drafts=card.binding))
    assert done["status"] == "published" and done["version"] == 1
    assert len(versions(engine, tenant)) == 1


def test_a_draft_edited_after_the_card_is_refused_and_nothing_is_published(engine, tenant):
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    card = card_of(engine, tenant, "architect.publish_agent", id="helper")
    run(save_agent(engine, tenant, agent_spec(id="helper", instructions="Say something else."), allowlist=allowlist()))
    refused = run(publish_agent(engine, tenant, "helper", run_id="r-1", approved_drafts=card.binding))
    assert refused["error"]["code"] == CHANGED_SINCE_APPROVAL
    assert "after the approval card was shown" in refused["error"]["message"]
    assert versions(engine, tenant) == []
    # The Architect asks again: the new card shows the new draft, and that one publishes.
    again = card_of(engine, tenant, "architect.publish_agent", id="helper")
    assert again.binding != card.binding
    assert run(publish_agent(engine, tenant, "helper", approved_drafts=again.binding))["version"] == 1


def test_a_draft_edited_and_put_back_is_the_draft_that_was_shown(engine, tenant):
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    card = card_of(engine, tenant, "architect.publish_agent", id="helper")
    run(save_agent(engine, tenant, agent_spec(id="helper", instructions="Other."), allowlist=allowlist()))
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    assert run(publish_agent(engine, tenant, "helper", approved_drafts=card.binding))["status"] == "published"


def test_a_card_that_lists_another_draft_publishes_nothing(engine, tenant):
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    run(save_agent(engine, tenant, agent_spec(id="second", name="Second"), allowlist=allowlist()))
    other = card_of(engine, tenant, "architect.publish_agent", id="second")
    refused = run(publish_agent(engine, tenant, "helper", approved_drafts=other.binding))
    assert refused["error"]["code"] == CHANGED_SINCE_APPROVAL and versions(engine, tenant) == []


# ----------------------------------------------------------------------------------- the Architect's workflow publish


def test_a_workflow_draft_edited_after_the_card_is_refused(engine, tenant):
    spec = ArchitectWorkflowSpec(name="Daily", id="daily", steps=[{"kind": "tool", "id": "stamp", "tool": "clock.now"}])
    run(save_workflow(engine, tenant, spec, allowlist=allowlist()))
    card = card_of(engine, tenant, "architect.publish_workflow", id="daily")
    edited = ArchitectWorkflowSpec(
        name="Daily", id="daily", steps=[{"kind": "tool", "id": "stamp", "tool": "clock.now"},
                                         {"kind": "tool", "id": "stamp_again", "tool": "clock.now"}])
    run(save_workflow(engine, tenant, edited, allowlist=allowlist()))
    refused = run(publish_workflow(engine, tenant, "daily", approved_drafts=card.binding))
    assert refused["error"]["code"] == CHANGED_SINCE_APPROVAL
    assert versions(engine, tenant, "workflow_versions") == []
    again = card_of(engine, tenant, "architect.publish_workflow", id="daily")
    assert run(publish_workflow(engine, tenant, "daily", approved_drafts=again.binding))["version"] == 1


def test_a_publish_with_agents_card_binds_the_workflow_and_every_agent_draft(engine, tenant):
    workflow_with_agent(engine, tenant)
    card = card_of(engine, tenant, "architect.publish_workflow", id="uses-helper", publish_agents=True)
    assert len(card.binding) == 2  # the workflow and the agent it runs
    plain = plain_binding(engine, tenant)  # no card is raised for it: the agent is unpublished
    assert len(plain) == 1 and set(plain) < set(card.binding)
    done = run(publish_workflow(engine, tenant, "uses-helper", publish_agents=True, approved_drafts=card.binding))
    assert done["status"] == "published" and done["published_agents"][0]["id"] == "helper"


def test_an_agent_draft_edited_after_a_publish_with_agents_card_publishes_nothing(engine, tenant):
    workflow_with_agent(engine, tenant)
    card = card_of(engine, tenant, "architect.publish_workflow", id="uses-helper", publish_agents=True)
    run(save_agent(engine, tenant, agent_spec(id="helper", instructions="Changed after the card."), allowlist=allowlist()))
    refused = run(publish_workflow(engine, tenant, "uses-helper", publish_agents=True, approved_drafts=card.binding))
    assert refused["error"]["code"] == CHANGED_SINCE_APPROVAL and "Helper" in refused["error"]["message"]
    assert versions(engine, tenant) == [] and versions(engine, tenant, "workflow_versions") == []


def test_a_card_without_the_agents_does_not_publish_agent_drafts(engine, tenant):
    """The card showed the workflow alone; a call that now publishes the agents too was never shown them."""
    workflow_with_agent(engine, tenant)
    plain = plain_binding(engine, tenant)
    refused = run(publish_workflow(engine, tenant, "uses-helper", publish_agents=True, approved_drafts=plain))
    assert refused["error"]["code"] == CHANGED_SINCE_APPROVAL
    assert versions(engine, tenant) == [] and versions(engine, tenant, "workflow_versions") == []


# ---------------------------------------------------------- what the begin step records, and what the call finds


class FakeEvents:
    """The event log of one run: `get_event(tenant, run, key)` answers the recorded waiting events."""

    def __init__(self, **waiting: dict[str, Any]) -> None:
        self.waiting = {f"tool:{call}:approval:waiting": data for call, data in waiting.items()}

    def get_event(self, tenant_id: str, run_id: str, key: str) -> Any:
        data = self.waiting.get(key)
        return None if data is None else SimpleNamespace(data=data)


def test_the_begin_step_records_the_binding_with_the_card(engine, tenant, monkeypatch):
    from eap_worker import runtime

    registry = ToolRegistry()
    register_architect_tools(registry)
    monkeypatch.setattr(runtime, "get_runtime", lambda: SimpleNamespace(registry=registry, engine=engine))
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    facts = capabilities._card_facts(tenant, {"tool_name": "architect__publish_agent", "args": {"id": "helper"}})
    assert "version 1" in facts["summary"] and len(facts["binding"]) == 1
    assert capabilities._card_facts(tenant, {"tool_name": "architect__list_created_agents", "args": {}}).get("binding") is None


def test_the_approved_call_reads_the_binding_of_its_own_card():
    events = FakeEvents(call_1={"binding": {"a": "h1"}}, call_2={"summary": "an older card"})
    assert card_binding.approved_binding(events, "t", "r", "call_1") == {"a": "h1"}
    assert card_binding.approved_binding(events, "t", "r", "call_2") is None  # a card recorded without one
    assert card_binding.approved_binding(events, "t", "r", "call_3") is None


def test_a_card_without_a_binding_publishes_nothing(engine, tenant, monkeypatch):
    """The registered tool: a waiting event that records no binding approves no publish."""
    from eap_runtime import InMemorySideEffectStore
    from eap_worker import architect_tools, runtime

    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    events = FakeEvents(call_old={"summary": "recorded before cards were bound"})
    monkeypatch.setattr(runtime, "get_runtime", lambda: SimpleNamespace(engine=engine, event_log=events))
    deps = SimpleNamespace(tenant_id=tenant, run_id=uuid.uuid4(), side_effects=InMemorySideEffectStore(),
                           read_only=False, spec=None)
    ctx = SimpleNamespace(deps=deps, tool_call_id="call_old")
    result = run(architect_tools._publish_agent(ctx, "helper"))
    assert result["error"]["code"] == CHANGED_SINCE_APPROVAL and "did not record" in result["error"]["message"]
    assert versions(engine, tenant) == []


def test_the_registered_tool_publishes_under_a_card_that_bound_the_draft(engine, tenant, monkeypatch):
    from eap_runtime import InMemorySideEffectStore
    from eap_worker import architect_tools, runtime

    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    card = card_of(engine, tenant, "architect.publish_agent", id="helper")
    events = FakeEvents(call_1={"binding": card.binding})
    monkeypatch.setattr(runtime, "get_runtime", lambda: SimpleNamespace(engine=engine, event_log=events))
    monkeypatch.setattr(architect_tools, "record_provenance", _async_noop)
    deps = SimpleNamespace(tenant_id=tenant, run_id=uuid.uuid4(), side_effects=InMemorySideEffectStore(),
                           read_only=False, spec=None)
    ctx = SimpleNamespace(deps=deps, tool_call_id="call_1")
    run(save_agent(engine, tenant, agent_spec(id="helper", instructions="Edited while the card waited."), allowlist=allowlist()))
    refused = run(architect_tools._publish_agent(ctx, "helper"))
    assert refused["error"]["code"] == CHANGED_SINCE_APPROVAL and versions(engine, tenant) == []
    # the same card, the draft put back: it publishes
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    ctx = SimpleNamespace(deps=deps, tool_call_id="call_1")
    deps.side_effects = InMemorySideEffectStore()
    assert run(architect_tools._publish_agent(ctx, "helper"))["version"] == 1


async def _async_noop(*_args: Any, **_kwargs: Any) -> None:
    return None


# ------------------------------------------------------------------------------------------- the control tools


def test_a_control_publish_card_binds_the_draft_of_the_id_it_names(engine, tenant):
    run(save_agent(engine, tenant, agent_spec(id="helper"), allowlist=allowlist()))
    spec = ArchitectWorkflowSpec(name="Daily", id="daily", steps=[{"kind": "tool", "id": "stamp", "tool": "clock.now"}])
    run(save_workflow(engine, tenant, spec, allowlist=allowlist()))
    with engine.connect() as conn:
        agent_id = str(conn.execute(text("SELECT id FROM agents WHERE tenant_id = :t"), {"t": tenant}).scalar_one())
        workflow_id = str(conn.execute(text("SELECT id FROM workflows WHERE tenant_id = :t"), {"t": tenant}).scalar_one())
        assert card_binding.control_binding(
            conn.engine, tenant, "control__agent_publish", {"agent_id": agent_id}) == draft_binding(conn, tenant, "agent", agent_id)
    assert card_binding.control_binding(engine, tenant, "control__workflow_publish", {"workflow_id": workflow_id}) == {
        workflow_id: binding_hash(_draft(engine, "workflows", workflow_id))}
    assert card_binding.control_binding(engine, tenant, "control__agent_publish", {"agent_id": "not-a-uuid"}) is None
    assert card_binding.control_binding(engine, tenant, "control__agent_archive", {"agent_id": agent_id}) is None
    assert card_binding.control_binding(engine, tenant, "control__agent_publish", {"agent_id": str(uuid.uuid4())}) is None
    other = f"t_{uuid.uuid4().hex[:10]}"  # another tenant's definition is not bound for this one
    assert card_binding.control_binding(engine, other, "control__agent_publish", {"agent_id": agent_id}) is None


def _draft(engine, table: str, row_id: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT draft_spec FROM {table} WHERE id = :i"), {"i": row_id}).scalar_one()


def test_the_publish_argument_is_not_offered_to_the_model():
    from eap_worker import control_bridge

    schema = {
        "type": "object", "required": ["agent_id"],
        "properties": {"agent_id": {"type": "string"}, "approved_draft_hash": {"type": "string"}},
    }
    tool = SimpleNamespace(
        name="agent.publish", description="Publish.", input_schema=schema, meta={"fastmcp": {"tags": ["manage"]}})
    listed = control_bridge._from_listed(tool)
    assert listed.binds_draft is True and set(listed.input_schema["properties"]) == {"agent_id"}
    assert listed.input_schema["required"] == ["agent_id"]
    older = SimpleNamespace(
        name="agent.publish", description="Publish.", meta={"fastmcp": {"tags": ["manage"]}},
        input_schema={"type": "object", "properties": {"agent_id": {"type": "string"}}})
    assert control_bridge._from_listed(older).binds_draft is False


@pytest.mark.asyncio
async def test_a_control_publish_call_carries_the_hash_of_its_card_and_never_the_models(monkeypatch):
    from eap_runtime import InMemorySideEffectStore
    from eap_schemas.architect import control_tool_name
    from eap_worker import control_bridge, runtime
    from pydantic_ai.tools import ToolDefinition

    agent_id = str(uuid.uuid4())
    events = FakeEvents(call_1={"binding": {agent_id: "hash-of-the-shown-draft"}}, call_2={"summary": "old"})
    monkeypatch.setattr(runtime, "get_runtime", lambda: SimpleNamespace(event_log=events))
    sent: list[dict[str, Any]] = []

    async def fake_call(tenant_id, run_id, name, args, **_):
        sent.append({"name": name, **args})
        return {"version": 1}

    monkeypatch.setattr(control_bridge, "call_control", fake_call)
    toolset = control_bridge.ControlToolset()
    name = control_tool_name("agent.publish")

    def tool(binds: bool = True):
        return toolset._tool(ToolDefinition(
            name=name, description="x", parameters_json_schema={"type": "object"}, kind="unapproved",
            metadata={"control": "agent.publish", "control_kind": "manage", "binds_draft": binds}))

    def ctx(call_id: str):
        deps = SimpleNamespace(tenant_id="t1", run_id=uuid.uuid4(), side_effects=InMemorySideEffectStore(), read_only=False)
        return SimpleNamespace(deps=deps, tool_call_id=call_id)

    ok = await toolset.call_tool(
        name, {"agent_id": agent_id, "approved_draft_hash": "the-model-made-this-up"}, ctx("call_1"), tool())
    assert ok == {"version": 1}
    assert sent == [{"name": "agent.publish", "agent_id": agent_id, "approved_draft_hash": "hash-of-the-shown-draft"}]
    sent.clear()
    for call_id, binds, args in (
        ("call_2", True, {"agent_id": agent_id}),                     # a card recorded without a binding
        ("call_1", True, {"agent_id": str(uuid.uuid4())}),            # another draft than the card's
        ("call_1", False, {"agent_id": agent_id}),                    # a control plane that cannot hold the publish
    ):
        refused = await toolset.call_tool(name, args, ctx(call_id), tool(binds))
        assert refused["error"]["code"] in {CHANGED_SINCE_APPROVAL, "control_unavailable"}, refused
    assert sent == []  # none of them reached the control plane


# ---------------------------------------------------------------------------------------------- the secret card


@pytest.fixture
def keyring(monkeypatch):
    monkeypatch.setenv(KEY_ENV, generate_key())


def test_a_secret_card_for_an_existing_name_says_it_replaces_it(engine, tenant, keyring):
    SecretStore(engine, load_keyring()).put(tenant, "bluesky-token", FAKE_VALUE, "alice")
    card = secrets_request_card(engine, tenant, {"name": "bluesky-token", "purpose": "post to Bluesky"})
    assert card["secret"] == {"name": "bluesky-token", "exists": True}
    assert "Store a secret named 'bluesky-token' for: post to Bluesky." in card["summary"]
    assert "replaces the existing secret 'bluesky-token'" in card["summary"]
    assert FAKE_VALUE not in json.dumps(card)


def test_a_secret_card_for_a_new_name_does_not_say_it_replaces_anything(engine, tenant, keyring):
    SecretStore(engine, load_keyring()).put(tenant, "other-token", FAKE_VALUE, "alice")
    card = secrets_request_card(engine, tenant, {"name": "fresh-token", "purpose": "post"})
    assert card == {"secret": {"name": "fresh-token", "exists": False}}  # the registry's summary stands
    other_tenant = secrets_request_card(engine, f"t_{uuid.uuid4().hex[:10]}", {"name": "other-token", "purpose": "x"})
    assert other_tenant["secret"]["exists"] is False  # another tenant's secret is not this one's
    assert secrets_request_card(engine, tenant, {"name": "Not A Name", "purpose": "x"}) is None
    assert secrets_request_card(engine, tenant, {"purpose": "x"}) is None


def test_the_begin_step_adds_the_secret_card_to_the_waiting_payload(engine, tenant, keyring, monkeypatch):
    from eap_worker import runtime

    registry = ToolRegistry()
    register_platform_tools(registry)
    monkeypatch.setattr(runtime, "get_runtime", lambda: SimpleNamespace(registry=registry, engine=engine))
    SecretStore(engine, load_keyring()).put(tenant, "bluesky-token", FAKE_VALUE, "alice")
    taken = capabilities._card_facts(
        tenant, {"tool_name": "secrets__request", "args": {"name": "bluesky-token", "purpose": "post"}})
    assert taken["secret"] == {"name": "bluesky-token", "exists": True} and "replaces" in taken["summary"]
    free = capabilities._card_facts(
        tenant, {"tool_name": "secrets__request", "args": {"name": "new-token", "purpose": "post"}})
    assert free == {"secret": {"name": "new-token", "exists": False}}
    assert FAKE_VALUE not in json.dumps([taken, free])
