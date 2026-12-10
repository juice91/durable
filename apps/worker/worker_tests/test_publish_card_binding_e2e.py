"""A publish card binds to the draft it showed, through the real run: the Architect's call waits for a person, the
draft is edited while it waits, the person approves, and nothing is published (gap G1)."""

from __future__ import annotations

import uuid

from worker_tests.test_architect_e2e import GREETER, schema, tool_result, world  # noqa: F401 - fixtures
from worker_tests.test_tool_approval import wait_waiting


def approve(world, run_id: str) -> None:
    (waiting,) = wait_waiting(world.worker, uuid.UUID(run_id))
    r = world.api.post(
        f"/api/v1/runs/{run_id}/tool-approvals/{waiting['tool_call_id']}/approve", json={}, headers=world.h)
    assert r.status_code == 200, r.text


def waiting_binding(world, run_id: str) -> dict[str, str]:
    (row,) = world.sql(
        "SELECT data FROM execution_events WHERE run_id = :r AND event_key LIKE 'tool:%:approval:waiting'", r=run_id)
    return row["data"]["binding"]


def test_an_agent_edited_while_its_publish_card_waits_is_not_published(world):
    world.seed()
    world.free_call("architect.save_agent", {"spec": GREETER})
    run_id = world.architect_run("architect.publish_agent", {"id": "greeter"})
    (waiting,) = wait_waiting(world.worker, uuid.UUID(run_id))
    assert "version 1" in waiting["summary"]
    assert list(waiting_binding(world, run_id)) == [str(world.agent_row("greeter")["id"])]

    world.free_call("architect.save_agent", {"spec": {**GREETER, "instructions": "Be curt."}})  # after the card
    approve(world, run_id)
    result = tool_result(world.finish(run_id), "architect__publish_agent")
    assert result["error"]["code"] == "changed_since_approval", result
    assert world.agent_versions("greeter") == []

    # The Architect asks again; the new card shows the edited draft, and approving it publishes that draft.
    again = world.architect_run("architect.publish_agent", {"id": "greeter"})
    approve(world, again)
    published = tool_result(world.finish(again), "architect__publish_agent")
    assert published["status"] == "published" and published["version"] == 1
    (version,) = world.agent_versions("greeter")
    assert version["spec"]["instructions"] == "Be curt."


def test_an_unchanged_draft_publishes_under_its_card(world):
    world.seed()
    world.free_call("architect.save_agent", {"spec": GREETER})
    run_id, run = world.approved_call("architect.publish_agent", {"id": "greeter"})
    assert tool_result(run, "architect__publish_agent")["version"] == 1
    assert len(world.agent_versions("greeter")) == 1


def test_a_workflow_edited_while_its_publish_card_waits_is_not_published(world):
    world.seed()
    flow = {"name": "Stamp", "id": "stamp-flow", "steps": [{"kind": "tool", "id": "stamp", "tool": "clock.now", "params": {}}]}
    world.free_call("architect.save_workflow", {"spec": flow})
    run_id = world.architect_run("architect.publish_workflow", {"id": "stamp-flow"})
    (waiting,) = wait_waiting(world.worker, uuid.UUID(run_id))
    assert len(waiting_binding(world, run_id)) == 1

    edited = {**flow, "steps": [*flow["steps"], {"kind": "tool", "id": "stamp_again", "tool": "clock.now", "params": {}}]}
    world.free_call("architect.save_workflow", {"spec": edited})
    approve(world, run_id)
    result = tool_result(world.finish(run_id), "architect__publish_workflow")
    assert result["error"]["code"] == "changed_since_approval", result
    assert world.sql("SELECT 1 FROM workflow_versions WHERE tenant_id = :t") == []
