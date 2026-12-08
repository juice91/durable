"""Publishing a workflow with `mcp_tool` steps: the server and the tool are checked against what was listed, and the
published version records which server and which schema it was built for (the pin)."""

from __future__ import annotations

import json
import uuid

import pytest
from eap_db.testing import delete_tenant_rows
from eap_run_store.definition_errors import DefinitionConflict, DefinitionInvalid
from eap_run_store.definitions import publish_workflow, restore_workflow_version
from eap_run_store.external_access import workflow_effects
from eap_run_store.mcp_publish import ServerListing, ToolListing, mcp_server_refs
from eap_run_store.workflow_checks import WARNING_MCP_SIDE_EFFECT, reference_problems
from eap_schemas.mcp import mcp_tool_schema_hash
from eap_schemas.workflows import WorkflowSpec
from sqlalchemy import text

SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "priority": {"type": "integer"}},
    "required": ["title"],
    "additionalProperties": False,
}


def tool(schema=SCHEMA, read_only=False) -> ToolListing:
    return ToolListing(schema, read_only, mcp_tool_schema_hash(schema, read_only))


def step(**fields) -> dict:
    return {"id": "create_issue", "type": "mcp_tool", "server": "tracker", "tool": "create_issue",
            "input": {"title": {"$ref": "input.title"}}, **fields}


def body(*steps) -> dict:
    steps = steps or (step(),)
    return {
        "name": "wf",
        "input_schema": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]},
        "start": steps[0]["id"],
        "steps": list(steps),
    }


@pytest.fixture
def world(engine):
    tenant = f"mcppub_{uuid.uuid4().hex[:10]}"

    class World:
        def server(self, name: str = "tracker", enabled: bool = True) -> str:
            server_id = str(uuid.uuid4())
            with engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO mcp_servers (id, tenant_id, name, url, transport, enabled, created_at, updated_at)"
                         " VALUES (:i, :t, :n, 'https://mcp.example.com/mcp', 'streamable_http', :e, now(), now())"),
                    {"i": server_id, "t": tenant, "n": name, "e": enabled},
                )
            return server_id

        def listing(self, server_id: str, ref: str = "tracker", tools=None, error: str | None = None) -> dict:
            if tools is None and error is None:
                tools = {"create_issue": tool()}
            return {ref: ServerListing(server_id, "tracker", tools, error)}

        def workflow(self, draft: dict) -> str:
            wid = str(uuid.uuid4())
            with engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO workflows (id, tenant_id, name, draft_spec, created_at, updated_at)"
                         " VALUES (:i, :t, :n, CAST(:s AS jsonb), now(), now())"),
                    {"i": wid, "t": tenant, "n": f"wf-{wid[:8]}", "s": json.dumps(draft)},
                )
            return wid

        def draft(self, wid: str, draft: dict) -> None:
            with engine.begin() as conn:
                conn.execute(text("UPDATE workflows SET draft_spec = CAST(:s AS jsonb) WHERE id = :i"),
                             {"s": json.dumps(draft), "i": wid})

        def publish(self, wid: str, listings=None):
            with engine.begin() as conn:
                return publish_workflow(conn, tenant, wid, created_by="u", mcp_listings=listings)

        def refusal(self, draft: dict, listings=None) -> str:
            wid = self.workflow(draft)
            with pytest.raises(DefinitionInvalid) as refused:
                self.publish(wid, listings)
            return refused.value.detail

        def restore(self, wid: str, version: int, listings=None):
            with engine.begin() as conn:
                return restore_workflow_version(conn, tenant, wid, version, created_by="u", mcp_listings=listings)

        def problems(self, draft: dict) -> list[str]:
            with engine.connect() as conn:
                return reference_problems(conn, WorkflowSpec.model_validate(draft), tenant)

        def effects(self, spec: dict):
            with engine.connect() as conn:
                return workflow_effects(conn, tenant, WorkflowSpec.model_validate(spec)).side_effects

    World.tenant = tenant
    yield World()
    with engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "workflow_versions", "workflows", "mcp_servers")


def test_the_server_refs_of_a_spec_are_those_of_its_steps_at_every_depth():
    inner = step(id="inner", server="wiki", input={})
    loop = {"id": "each", "type": "foreach", "items": {"$ref": "input.title"}, "max_items": 2,
            "body": {"start": "inner", "steps": [inner]}}
    unbound = {"id": "later", "type": "mcp_tool", "tool": "x"}
    spec = WorkflowSpec.model_validate(body({**step(), "next": "each"}, {**loop, "next": "later"}, unbound))
    assert mcp_server_refs(spec) == ["tracker", "wiki"]


def test_a_server_must_be_chosen_exist_and_be_enabled(world):
    unbound = {k: v for k, v in step().items() if k != "server"}
    assert world.problems(body(unbound)) == ["step 'create_issue': no MCP server is chosen; choose one before publishing"]
    assert world.problems(body()) == ["step 'create_issue': MCP server 'tracker' was not found"]
    world.server(enabled=False)
    assert world.problems(body()) == ["step 'create_issue': MCP server 'tracker' is disabled"]


def test_a_server_is_named_by_name_or_id_and_a_published_step_follows_its_pin(world):
    server_id = world.server()
    assert world.problems(body()) == []
    assert world.problems(body(step(server=server_id))) == []
    pin = {"server_id": server_id, "schema_hash": "a" * 64, "read_only": False}
    assert world.problems(body(step(server="renamed_since", pin=pin))) == []


def test_publish_is_refused_when_the_tools_were_not_listed(world):
    server_id = world.server()
    assert "step 'create_issue': the tools of MCP server 'tracker' were not listed" in world.refusal(body())
    detail = world.refusal(body(), world.listing(server_id, tools=None, error="connect_failed"))
    assert "step 'create_issue': the tools of MCP server 'tracker' could not be listed (connect_failed)" in detail


def test_a_listing_of_another_server_row_is_not_used(world):
    world.server()
    detail = world.refusal(body(), world.listing(str(uuid.uuid4())))
    assert "MCP server 'tracker' changed while publishing" in detail


def test_publish_is_refused_for_a_tool_the_server_does_not_have(world):
    listings = world.listing(world.server(), tools={"other": tool()})
    assert "step 'create_issue': MCP server 'tracker' has no tool 'create_issue'" in world.refusal(body(), listings)


def test_literal_input_is_checked_against_the_tool_schema_without_quoting_values(world):
    listings = world.listing(world.server())
    detail = world.refusal(body(step(input={"title": "ok", "priority": "very-secret-value"})), listings)
    assert "step 'create_issue': input 'priority' does not match the input schema of tool 'create_issue'" in detail
    assert "'type'" in detail and "very-secret-value" not in detail
    assert "'required'" in world.refusal(body(step(input={})), listings)
    assert "'additionalProperties'" in world.refusal(body(step(input={"title": "a", "nope": 1})), listings)


def test_values_known_only_at_run_time_are_not_checked_at_publish(world):
    listings = world.listing(world.server())
    wid = world.workflow(body(step(input={
        "title": {"$template": "Issue {{ input.title }}"}, "priority": {"$ref": "input.title"}})))
    assert world.publish(wid, listings).version["version"] == 1


def test_the_version_records_the_pin_and_hashes_like_the_draft(world):
    server_id = world.server()
    forged = {"server_id": str(uuid.uuid4()), "schema_hash": "f" * 64, "read_only": True}
    wid = world.workflow(body(step(pin=forged)))
    published = world.publish(wid, world.listing(server_id))
    pin = published.version["spec"]["steps"][0]["pin"]
    assert pin == {"server_id": server_id, "schema_hash": tool().schema_hash, "read_only": False}
    (warning,) = [w for w in published.warnings if w["code"] == WARNING_MCP_SIDE_EFFECT]
    assert warning["path"] == "steps[0]" and "step 'create_issue'" in warning["message"]
    with pytest.raises(DefinitionConflict, match="no changes since version 1"):
        world.publish(wid, world.listing(server_id))


def test_a_read_only_tool_publishes_without_the_warning(world):
    listings = world.listing(world.server(), tools={"create_issue": tool(read_only=True)})
    published = world.publish(world.workflow(body()), listings)
    assert published.version["spec"]["steps"][0]["pin"]["read_only"] is True
    assert [w for w in published.warnings if w["code"] == WARNING_MCP_SIDE_EFFECT] == []


def test_a_changed_tool_makes_an_unchanged_draft_publishable_again(world):
    server_id = world.server()
    wid = world.workflow(body())
    first = world.publish(wid, world.listing(server_id))
    changed = tool({**SCHEMA, "required": []})
    second = world.publish(wid, world.listing(server_id, tools={"create_issue": changed}))
    assert second.version["version"] == 2
    assert second.version["spec_hash"] == first.version["spec_hash"]
    assert second.version["spec"]["steps"][0]["pin"]["schema_hash"] == changed.schema_hash


def test_a_restore_pins_what_the_server_lists_now(world):
    server_id = world.server()
    wid = world.workflow(body())
    world.publish(wid, world.listing(server_id))
    world.draft(wid, body(step(input={"title": "fixed"})))
    world.publish(wid, world.listing(server_id))
    with pytest.raises(DefinitionInvalid, match="were not listed"):
        world.restore(wid, 1)
    changed = tool({**SCHEMA, "required": []})
    restored = world.restore(wid, 1, world.listing(server_id, tools={"create_issue": changed}))
    assert restored.version["version"] == 3
    assert restored.version["spec"]["steps"][0]["pin"]["schema_hash"] == changed.schema_hash
    assert restored.version["spec"]["steps"][0]["input"] == {"title": {"$ref": "input.title"}}


def test_restoring_the_same_spec_with_the_same_pins_changes_nothing(world):
    server_id = world.server()
    wid = world.workflow(body())
    world.publish(wid, world.listing(server_id))
    changed = world.listing(server_id, tools={"create_issue": tool({**SCHEMA, "required": []})})
    world.publish(wid, changed)  # version 2: same spec, new pin
    with pytest.raises(DefinitionConflict, match="same spec as the latest version 2"):
        world.restore(wid, 1, changed)
    assert world.restore(wid, 1, world.listing(server_id)).version["version"] == 3


def test_only_a_tool_that_is_not_read_only_counts_as_a_side_effect(world):
    pin = {"server_id": str(uuid.uuid4()), "schema_hash": "a" * 64, "read_only": False}
    assert world.effects(body(step(pin=pin))) == ("mcp:tracker/create_issue",)
    assert world.effects(body(step())) == ("mcp:tracker/create_issue",)
    assert world.effects(body(step(pin={**pin, "read_only": True}))) == ()
