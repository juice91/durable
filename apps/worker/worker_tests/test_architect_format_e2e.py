"""The Architect format's new step kinds, end to end (P1 of the import design): a draft with a loop, an approval and a
parallel step saved from the restricted format publishes and runs on the in-process worker with scripted models, and a
draft with a todo step saves and never publishes."""

from __future__ import annotations

import json
import time
import uuid

from worker_tests import test_architect_e2e as architect_e2e
from worker_tests.test_architect_e2e import API, GREETER, tool_result

# The Architect's test world (tenant, API client, in-process worker) is the one of the milestone's acceptance tests.
schema, world = architect_e2e.schema, architect_e2e.world

TICKETS = {"type": "object", "properties": {"names": {"type": "array", "items": {"type": "string"}}},
           "required": ["names"], "additionalProperties": False}

FLOW = {
    "name": "Greet everyone", "id": "greet-everyone", "input_schema": TICKETS,
    "steps": [
        {"kind": "foreach", "id": "each", "items": {"$ref": "input.names"}, "max_items": 5, "concurrency": 2,
         "body": {"steps": [{"kind": "agent", "id": "greet", "agent": "greeter",
                             "input": {"prompt": {"$ref": "loop.each.item"}}}]}},
        {"kind": "loop", "id": "refine", "max_iterations": 3,
         "until": {"op": "contains", "left": {"$ref": "steps.write.output"}, "right": "Echo"},
         "body": {"steps": [{"kind": "agent", "id": "write", "agent": "greeter", "input": {"prompt": "sum up"}}]}},
        {"kind": "approval", "id": "ok", "prompt": "Send the greetings?", "timeout": "PT1H"},
        {"kind": "parallel", "id": "both", "branches": [
            {"kind": "tool", "id": "stamp", "tool": "clock.now"},
            {"id": "thank", "agent": "greeter", "prompt": "thank them"},
        ]},
        {"kind": "tool", "id": "ret_sent", "tool": "workflow.return", "params": {"value": {
            "$template": {"greetings": "{{ steps.each.output }}", "rounds": "{{ steps.refine.output.iterations }}",
                          "thanks": "{{ steps.thank.output }}"}}}},
    ],
}
TODO_FLOW = {
    "name": "Unfinished", "id": "unfinished", "steps": [
        {"kind": "tool", "id": "stamp", "tool": "clock.now"},
        {"kind": "foreach", "id": "each", "items": "{{input}}", "max_items": 2, "body": {"steps": [
            {"kind": "todo", "id": "open_item", "source_node_type": "n8n-nodes-base.code", "reason": "code_node"}]}},
    ],
}
OPEN_ITEM = "step 'open_item': open item (todo): code_node from n8n-nodes-base.code; replace the step before publishing"


def _wait_for_step(world, run_id: str, step_id: str, timeout: float = 60.0) -> None:
    """Until the run's step waits for a person; a run that ends first fails here with its error."""
    deadline = time.monotonic() + timeout
    while not world.sql("SELECT 1 FROM execution_events WHERE run_id = :r AND event_key = :k",
                        r=run_id, k=f"step:{step_id}:waiting"):
        run = world.worker.run_store.get_run(world.tenant, uuid.UUID(run_id))
        assert run is None or run["status"] not in ("completed", "failed", "cancelled"), (run["status"], run["error"])
        assert time.monotonic() < deadline, run and run["status"]
        time.sleep(0.05)


def test_a_loop_approval_and_parallel_draft_publishes_and_runs(world):
    world.seed()
    world.page_agent(GREETER)
    saved = world.page_workflow(FLOW)
    assert saved["published"] and saved["version"] == 1
    stored = world.get(f"/workflows/{saved['workflow_id']}/versions/1")["spec"]  # what a read returns
    assert [s["type"] for s in stored["steps"]] == ["foreach", "loop", "approval", "parallel", "tool", "agent", "tool"]

    run_id = str(uuid.uuid4())
    world.post(f"/workflows/{saved['workflow_id']}/runs", {"input": {"names": ["Ada", "Bo"]}, "run_id": run_id}, 202)
    _wait_for_step(world, run_id, "ok")
    world.post(f"/workflows/runs/{run_id}/steps/ok/approve")
    run = world.finish(run_id)
    output = json.loads(run["output"]) if isinstance(run["output"], str) else run["output"]
    assert output["rounds"] == 1 and output["thanks"] == "Echo: thank them"
    assert "Ada" in json.dumps(output["greetings"]) and "Bo" in json.dumps(output["greetings"])


def test_a_todo_draft_saves_and_publishing_names_the_open_item(world):
    world.seed()
    saved = world.page_workflow(TODO_FLOW, publish=False)
    assert saved["published"] is False and saved["version"] is None
    draft = world.get(f"/workflows/{saved['workflow_id']}")["draft_spec"]
    assert draft["steps"][1]["body"]["steps"][0]["tool_id"] == "import.todo"

    refused = world.api.post(f"{API}/workflows/{saved['workflow_id']}/versions", headers=world.h)
    assert refused.status_code == 422 and OPEN_ITEM in refused.text, refused.text

    page = world.api.post(
        f"{API}/architect/workflows", headers=world.h, json={"spec": {**TODO_FLOW, "id": "other"}, "publish": True})
    assert page.status_code == 422 and OPEN_ITEM in page.text, page.text
    assert world.sql("SELECT 1 FROM workflows WHERE tenant_id = :t AND slug = 'other'") == []  # nothing saved


def test_the_architect_keeps_a_todo_and_writes_none(world):
    world.seed()
    _, refused = world.free_call("architect.save_workflow", {"spec": TODO_FLOW})
    error = tool_result(refused, "architect__save_workflow")["error"]
    assert error["code"] == "todo_not_writable" and "open_item" in error["message"]
    assert world.sql("SELECT 1 FROM workflows WHERE tenant_id = :t") == []

    world.page_workflow(TODO_FLOW, publish=False)  # a person (or an importer) wrote the todo
    renamed = {**TODO_FLOW, "name": "Still unfinished"}
    _, kept = world.free_call("architect.save_workflow", {"spec": renamed})
    assert tool_result(kept, "architect__save_workflow")["status"] == "draft"
