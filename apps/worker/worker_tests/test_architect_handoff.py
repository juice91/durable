"""`workflows__ask_architect`, end to end: the API briefs, the Architect runs as a child of the Bot's run with read tools
and a save of that one workflow, and the Bot gets the draft back. Real Postgres, the in-process worker, the API."""

from __future__ import annotations

import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "api"))

from api_tests.conftest import dev_auth_mode  # noqa: E402,F401 - autouse fixture
from api_tests.mcp_control_helpers import secrets_key, world  # noqa: E402,F401 - fixtures
from eap_api.services import architect as architect_service  # noqa: E402
from eap_run_store import EventLog, RunStore  # noqa: E402
from eap_worker import models  # noqa: E402
from worker_tests.conftest import event_rows  # noqa: E402
from worker_tests.test_workflow_management import (  # noqa: E402,F401 - fixtures
    drafted,
    durable,
    engine_for_allowlist,
    finish,
    published,
    seam,
    versions,
)

FIXED = {"name": "Routine", "steps": [{"id": "done", "kind": "tool", "tool": "workflow.return",
                                      "params": {"value": "fixed"}}]}


class Architect:
    """The scripted Architect: it saves `spec` under `save_as` (None: the id the brief names), then answers."""

    def __init__(self) -> None:
        self.spec: dict[str, Any] = FIXED
        self.save_as: str | None = None
        self.briefs: list[str] = []
        self.offered: set[str] = set()
        self.saved: list[Any] = []
        self.agent: dict[str, Any] | None = None  # saved first, as a new or revised agent

    def plan(self, messages: list[Any], info: Any) -> tuple[str, Any]:
        returns = models._tool_returns(messages)
        if returns:
            self.saved.append(returns[-1].content)
        if len(returns) >= (1 if self.agent is None else 2):
            return "text", "I replaced the returned value."
        brief = models._last_prompt(messages)
        self.briefs.append(brief)
        self.offered = {t.name for t in info.function_tools}
        if self.agent is not None and not returns:
            return "tool", ("architect__save_agent", {"spec": self.agent, "confirm": True})
        named = re.search(r"using id '([a-z0-9-]+)'", brief)
        assert named, brief
        spec = {**self.spec, "id": self.save_as or named.group(1)}
        return "tool", ("architect__save_workflow", {"spec": spec, "confirm": True})


@pytest.fixture
def architect(seam, worker, monkeypatch) -> Architect:  # noqa: F811
    """The tenant's built-in Architect, on a scripted model."""
    scripted = Architect()
    monkeypatch.setattr(architect_service, "seed_model", lambda: "test:ticket")
    monkeypatch.setattr(models, "scripted_ticket_model", lambda: models._planned_model(scripted.plan, "scripted-architect"))
    scripted.agent_id = architect_service.ensure_seed(seam.world.app.state.database_engine, seam.tenant, "alice")[0]["architect_agent_id"]
    return scripted


def hand_over(seam, durable, worker, wid: str, **args: Any):  # noqa: F811
    run_id = durable("ask_architect", {"workflow_id": wid, "problem": "It returns the wrong value.", **args})
    return run_id, finish(seam, worker, run_id)["output"]


def children(seam, run_id: uuid.UUID) -> list[Any]:
    return seam.world.sql(
        "SELECT id, agent_id, on_behalf_of, status FROM runs WHERE tenant_id = :t AND parent_run_id = :r",
        t=seam.tenant, r=str(run_id))


def draft_value(seam, wid: str) -> str:
    return seam.world.sql("SELECT draft_spec FROM workflows WHERE id = :w", w=wid)[0][0]["steps"][0]["input"]["value"]


def test_the_architect_drafts_a_fix_and_publishes_nothing(seam, durable, worker, architect):  # noqa: F811
    wid = drafted(seam)
    published(seam, worker, wid)
    run_id, output = hand_over(seam, durable, worker, wid)

    (child,) = children(seam, run_id)
    assert (str(child.agent_id), child.on_behalf_of, child.status) == (architect.agent_id, "alice", "completed")
    assert "<handoff_data>" in architect.briefs[0] and "It returns the wrong value." in architect.briefs[0]
    assert "architect__save_workflow" in architect.offered and "platform__get_workflow" in architect.offered
    writes = {n for n in architect.offered if n.startswith("architect__") and not n.startswith(("architect__list_", "architect__get_"))}
    assert writes == {"architect__save_agent", "architect__save_workflow"}, architect.offered
    assert not [n for n in architect.offered if n.startswith("control__") or n == "platform__list_capabilities"]
    assert architect.saved[0]["status"] == "draft", architect.saved

    assert draft_value(seam, wid) == "fixed" and versions(seam, wid) == 1
    assert "drafted" in output and "workflows__publish" in output and "I replaced the returned value." in output
    assert str(child.id) in output
    types = [type_ for _seq, _key, type_, _data in event_rows(worker.engine, run_id)]
    assert "agent_tool_started" in types and "agent_tool_completed" in types
    assert "tool_approval_waiting" not in types


def test_the_handed_over_architect_saves_no_other_definition(seam, durable, worker, architect):  # noqa: F811
    wid = drafted(seam)
    published(seam, worker, wid)
    architect.save_as = "something-else"
    _run_id, output = hand_over(seam, durable, worker, wid)
    assert architect.saved[0]["error"]["code"] == "handoff_scope", architect.saved
    assert seam.world.sql("SELECT count(*) FROM workflows WHERE tenant_id = :t", t=seam.tenant)[0][0] == 1
    assert draft_value(seam, wid) == "ok" and "unchanged" in output


def test_an_infrastructure_failure_starts_no_architect(seam, durable, worker, architect):  # noqa: F811
    wid = drafted(seam)
    published(seam, worker, wid)
    failed = uuid.uuid4()
    runs, events = RunStore(worker.engine), EventLog(worker.engine)
    runs.create_workflow_run(seam.tenant, wid, 1, "{}", failed)
    error = "ModelHTTPError: the model provider returned HTTP 500"
    events.append(seam.tenant, failed, "end", "run_failed",
                  {"status": "failed", "error": error, "error_code": "model_http_error", "step_id": "done"})
    runs.set_status(seam.tenant, failed, "failed", None, error)
    run_id, output = hand_over(seam, durable, worker, wid, run_id=str(failed))
    assert "infrastructure_failure" in output and "model_provider" in output
    assert children(seam, run_id) == [] and architect.briefs == []


WRITER = {"id": "reply-writer", "name": "Reply writer", "instructions": "Write one short reply.", "model": "test:echo",
          "output_schema": {"type": "object", "properties": {"post": {"type": "string"}, "refusal": {"type": "string"}},
                            "required": ["post", "refusal"], "additionalProperties": False}}
USES_WRITER = {"name": "Routine", "steps": [{"id": "write", "kind": "agent", "agent": "reply-writer", "prompt": "write"}]}


def agent_rows(seam, slug: str) -> list[Any]:
    return seam.world.sql(
        "SELECT a.id, a.draft_spec, (SELECT count(*) FROM agent_versions v WHERE v.agent_id = a.id) AS versions "
        "FROM agents a WHERE a.tenant_id = :t AND a.slug = :s", t=seam.tenant, s=slug)


def test_the_hand_off_drafts_the_agent_a_fix_needs(seam, durable, worker, architect):  # noqa: F811
    wid = drafted(seam)
    published(seam, worker, wid)
    architect.agent, architect.spec = WRITER, USES_WRITER
    run_id, output = hand_over(seam, durable, worker, wid)

    assert [s["status"] for s in architect.saved] == ["draft", "draft"], architect.saved
    (agent,) = agent_rows(seam, "reply-writer")
    assert agent.versions == 0 and versions(seam, wid) == 1  # drafts only: nothing was published
    draft = seam.world.sql("SELECT draft_spec FROM workflows WHERE id = :w", w=wid)[0][0]
    assert draft["steps"][0]["agent_id"] == str(agent.id)
    for part in ("drafted", "Reply writer", f"/agents/{agent.id}/editor", "publish_card", "publish_agents"):
        assert part in output, (part, output)
    assert "Publish these agents too" not in output  # no trip to Studio: the card publishes the agent with the workflow
    assert "tool_approval_waiting" not in [t for _s, _k, t, _d in event_rows(worker.engine, run_id)]  # the hand-off itself
    with seam.world.rest() as c:  # what the card's approval does, here by hand
        r = c.post(f"/workflows/{wid}/versions", json={"publish_agents": True}, headers=seam.headers)
    assert r.status_code == 201, r.text
    assert agent_rows(seam, "reply-writer")[0].versions == 1


def test_the_hand_off_does_not_overwrite_an_agent_the_workflow_does_not_run(seam, durable, worker, architect):  # noqa: F811
    wid = drafted(seam)
    published(seam, worker, wid)
    with seam.world.rest() as c:
        spec = {"name": "Reply writer", "instructions": "Mine.", "model": {"provider": "test", "name": "echo"}}
        other = c.post("/agents", json={"spec": spec}, headers=seam.headers).json()["id"]
    seam.world.sql("UPDATE agents SET slug = 'reply-writer' WHERE id = :a", a=other)
    architect.agent = WRITER
    _run_id, output = hand_over(seam, durable, worker, wid)

    assert architect.saved[0]["error"]["code"] == "handoff_scope", architect.saved
    assert agent_rows(seam, "reply-writer")[0].draft_spec["instructions"] == "Mine."
    assert "'agents': []" not in output
