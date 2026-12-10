"""Each phase-1 operation end to end (design: "Studio operations as cards"): a Bot's durable run proposes it, the run waits
on the card, a person approves through the REST route with the card's hash, the change is made in that request, and the run
reads the minimal result. The worker is the in-process DBOS worker, the API a uvicorn thread, the database real Postgres."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "api"))

from api_tests.conftest import dev_auth_mode  # noqa: E402,F401 - autouse fixture
from api_tests.mcp_control_helpers import secrets_key, world  # noqa: E402,F401 - fixtures
from api_tests.test_operation_agent_publish import target as drafted_agent  # noqa: E402
from api_tests.test_operation_workflow_archive import make_workflow, workflow  # noqa: E402

from eap_api.services import architect as architect_service  # noqa: E402
from worker_tests.test_operations_gate import ALICE, approve, finish, proposing, seam  # noqa: E402,F401 - fixture
from worker_tests.test_tool_approval import wait_waiting  # noqa: E402


def result_of(run: dict[str, Any]) -> str:
    """The last tool result the run read: `Tool operations__propose outcome=success content=<minimal result>`."""
    out = run["output"]
    assert out.startswith("Tool operations__propose outcome=success content="), out
    return out.split("content=", 1)[1]


def ran_once(seam, operation: str) -> list[tuple]:
    rows = seam.world.sql(
        "SELECT outcome, actor_subject FROM audit_log WHERE tenant_id = :t AND action = :a", t=seam.tenant,
        a=f"operation.{operation}")
    return [tuple(r) for r in rows]


def test_end_to_end_run_cancel(seam, worker, client):
    victim = uuid.uuid4()
    worker.run_store.create_run(seam.tenant, uuid.UUID(seam.agent_id), 1, "hi", victim, actor=ALICE)
    run_id = proposing(seam, worker, client, "run.cancel", {"run_id": str(victim)}, "It is stuck.")
    (card,) = wait_waiting(worker, run_id)
    assert "Cancel" in card["summary"] and seam.world.sql(
        "SELECT status FROM runs WHERE id = :r", r=str(victim))[0][0] != "failed"
    approved = approve(seam, client, run_id, card)
    assert approved["operation"]["status"] == "succeeded"
    read = result_of(finish(seam, worker, run_id))
    assert "succeeded" in read and "run_cancelled" in read and str(victim) in read, read
    assert seam.world.sql("SELECT status FROM runs WHERE id = :r", r=str(victim))[0][0] == "failed"
    assert ran_once(seam, "run.cancel") == [("success", "alice")]


def test_end_to_end_agent_publish(seam, worker, client):
    agent_id = drafted_agent(seam, instructions="New instructions.")
    run_id = proposing(seam, worker, client, "agent.publish", {"agent_id": agent_id}, "The instructions are ready.")
    (card,) = wait_waiting(worker, run_id)
    assert "New instructions" in card["summary"] or "instructions" in card["summary"]
    before = seam.world.sql("SELECT count(*) FROM agent_versions WHERE agent_id = :a", a=agent_id)[0][0]
    approve(seam, client, run_id, card)
    read = result_of(finish(seam, worker, run_id))
    assert "succeeded" in read and agent_id in read, read
    assert seam.world.sql("SELECT count(*) FROM agent_versions WHERE agent_id = :a", a=agent_id)[0][0] == before + 1
    assert ran_once(seam, "agent.publish") == [("success", "alice")]


def test_end_to_end_workflow_archive(seam, worker, client):
    wid = make_workflow(seam)
    run_id = proposing(seam, worker, client, "workflow.archive", {"workflow_id": wid}, "Nobody uses it any more.")
    (card,) = wait_waiting(worker, run_id)
    assert "Nightly digest" in card["summary"] and workflow(seam, wid)["archived"] is False
    approve(seam, client, run_id, card)
    read = result_of(finish(seam, worker, run_id))
    assert "succeeded" in read and wid in read, read
    assert workflow(seam, wid)["archived"] is True
    assert ran_once(seam, "workflow.archive") == [("success", "alice")]


def test_end_to_end_architect_set_up(seam, worker, client, monkeypatch):
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:echo")
    run_id = proposing(seam, worker, client, "architect.set_up", {}, "The Architect page says it is not set up.")
    (card,) = wait_waiting(worker, run_id)
    assert "uses model test:echo" in card["summary"]
    approve(seam, client, run_id, card)
    read = result_of(finish(seam, worker, run_id))
    assert "succeeded" in read and "architect_agent_id" in read, read
    assert seam.world.sql("SELECT count(*) FROM agents WHERE tenant_id = :t AND builtin", t=seam.tenant)[0][0] == 3
    assert ran_once(seam, "architect.set_up") == [("success", "alice")]
