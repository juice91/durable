"""A turn started by an `architect`-scoped key (an MCP OAuth grant's backing key) is editor-like: the Architect saves drafts
and opens its publish, archive and schedule cards, a person approves them, and they execute with the authority of that
decision, never the starter's scopes. The same harness as test_architect_e2e (real Postgres, in-process worker, scripted
`test:approval` Architect model); the run is started as the key by the test, as the MCP tool `agent.chat` does."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

from eap_run_store import ApiKeyStore, RunActor

from eap_api.launcher import get_run_launcher
from worker_tests.test_architect_e2e import GREETER, schema, tool_result, world  # noqa: F401 - fixtures and helpers
from eap_schemas.run_options import RunOptions


def architect_key(world) -> str:  # noqa: F811
    made = ApiKeyStore(world.worker.engine).create(
        world.tenant, name="chat", created_by="test", scopes=["mcp", "architect"],
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    return made.record.id


def start_as_key(world, key_id: str, tool: str, args: dict) -> str:  # noqa: F811
    """One Architect turn (the scripted model calls `tool` once), started by the key and nobody else."""
    run_id = uuid.uuid4()
    architect = uuid.UUID(world.architect_id)
    version = world.agent_versions("architect")[-1]
    spec = {**version["spec"], "model": {"provider": "test", "name": "approval"}}
    input_text = json.dumps({"tool": tool, "args": args})
    world.worker.run_store.create_run(
        world.tenant, architect, version["version"], input_text, run_id,
        actor=RunActor(kind="api_key", subject=key_id, key_id=key_id), options=RunOptions(model_id="test:approval", model_overridden=True),
    )
    launcher = world.api.app.dependency_overrides[get_run_launcher]()
    launcher.launch(
        run_id=run_id, tenant_id=world.tenant, agent_id=architect, version=version["version"],
        spec_json=json.dumps(spec), input_text=input_text,
    )
    return str(run_id)


def morning(world, *, publish: bool) -> str:  # noqa: F811
    world.page_agent(GREETER)
    saved = world.page_workflow({
        "name": "Morning greeting", "id": "morning",
        "steps": [{"kind": "agent", "id": "greet", "agent": "greeter", "prompt": "{{input}}"}],
    }, publish=publish)
    return saved["workflow_id"]


def test_an_architect_scoped_turn_saves_a_draft_without_a_card_and_a_person_publishes_it(world):  # noqa: F811
    world.seed()
    morning(world, publish=False)
    assert world.sql("SELECT 1 FROM workflow_versions WHERE tenant_id = :t") == []
    key = architect_key(world)

    run_id = start_as_key(world, key, "architect.publish_workflow", {"id": "morning"})
    waiting = world.decide(run_id, True)  # a Studio person decides the card
    assert waiting["tool_name"] == "architect__publish_workflow"
    published = tool_result(world.finish(run_id), "architect__publish_workflow")
    assert published["version"] == 1 and published["status"] == "published"
    assert len(world.sql("SELECT 1 FROM workflow_versions WHERE tenant_id = :t")) == 1


def test_an_architect_scoped_turn_opens_an_archive_card_and_a_schedule_card(world):  # noqa: F811
    world.seed()
    wid = morning(world, publish=True)
    key = architect_key(world)

    run_id = start_as_key(world, key, "architect.set_workflow_schedule", {
        "workflow_id": "morning", "action": "create", "name": "Daily", "cron": "30 9 * * *", "timezone": "UTC",
        "input": {"input": "good morning"},
    })
    waiting = world.decide(run_id, True)
    assert waiting["tool_name"] == "architect__set_workflow_schedule"
    world.finish(run_id)
    assert [r["active"] for r in world.sql("SELECT active FROM workflow_schedules WHERE tenant_id = :t")] == [True]

    run_id = start_as_key(world, key, "architect.archive_workflow", {"id": "morning"})
    waiting = world.decide(run_id, True)
    assert waiting["tool_name"] == "architect__archive_workflow"
    assert tool_result(world.finish(run_id), "architect__archive_workflow")["archived"] is True
    assert wid and world.sql("SELECT archived FROM workflows WHERE tenant_id = :t AND slug = 'morning'")[0]["archived"] is True


def test_a_denied_card_of_an_architect_scoped_turn_changes_nothing(world):  # noqa: F811
    world.seed()
    morning(world, publish=False)
    run_id = start_as_key(world, architect_key(world), "architect.publish_workflow", {"id": "morning"})
    world.decide(run_id, False)
    world.finish(run_id)
    assert world.sql("SELECT 1 FROM workflow_versions WHERE tenant_id = :t") == []
