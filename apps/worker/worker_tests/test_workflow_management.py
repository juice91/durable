"""The `workflows.manage` capability in the worker: the `workflows__*` tools over the real API (uvicorn thread, real
Postgres), and the approval interrupt of a durable run (the in-process DBOS worker)."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "api"))

from api_tests.conftest import dev_auth_mode  # noqa: E402,F401 - autouse fixture
from api_tests.mcp_control_helpers import secrets_key, world  # noqa: E402,F401 - fixtures
from eap_run_store import AgentSupervisionStore, RunStore
from eap_run_store.actor import RunActor
from eap_runtime import InMemorySideEffectStore, SideEffectOutcomeUnknown, ToolRegistry
from eap_schemas import AgentSpec
from eap_schemas.architect import Allowlist, AllowlistTool, ArchitectWorkflowSpec, compile_workflow
from eap_schemas.supervision import WORKFLOW_MANAGEMENT_TOOL_NAMES
from eap_worker import workflow_management as management
from eap_worker.platform_tools import register_platform_tools
from worker_tests.conftest import APP_VERSION, enqueue_run, event_rows, wait_terminal
from worker_tests.lost_answer_server import refusing_port
from worker_tests.test_tool_approval import decide, wait_waiting
from worker_tests.workflow_run_helpers import enqueue_workflow_run

ALICE = RunActor(kind="user", subject="alice", on_behalf_of="alice", roles=("admin",))

# The Architect's authoring format, which the tools accept: compiled against the tenant's allowlist.
DRAFT = {"name": "Routine", "steps": [{"id": "done", "kind": "tool", "tool": "workflow.return",
                                      "params": {"value": "ok"}}]}
EDITED = {"name": "Routine", "steps": [{"id": "done", "kind": "tool", "tool": "workflow.return",
                                       "params": {"value": "better"}}]}


def bot_spec(model: str = "approval", supervision: dict[str, Any] | None = None, tools=("workflows.manage",)) -> dict:
    spec: dict[str, Any] = {"name": "Bot", "instructions": "Supervise.", "model": {"provider": "test", "name": model},
                            "tools": list(tools)}
    if supervision:
        spec["supervision"] = supervision
    return spec


@pytest.fixture
def seam(world, secrets_key, monkeypatch):  # noqa: F811
    monkeypatch.setenv("EAP_API_INTERNAL_URL", world.base)
    tenant, headers = world.tenant_of()
    spec = bot_spec()
    agent_id = world.publish_agent(headers, spec)
    run_id = uuid.uuid4()
    RunStore(world.app.state.database_engine).create_run(tenant, uuid.UUID(agent_id), 1, "hi", run_id, actor=ALICE)
    yield SimpleNamespace(world=world, tenant=tenant, headers=headers, agent_id=agent_id, run_id=str(run_id),
                          spec=AgentSpec.model_validate(spec))
    for table in ("agent_workflows", "agent_action_assessments", "audit_log", "side_effects"):
        world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=tenant)


def ctx_for(seam, call_id: str = "call_1", store: Any = None) -> Any:
    deps = SimpleNamespace(
        tenant_id=seam.tenant, run_id=uuid.UUID(seam.run_id), side_effects=store or InMemorySideEffectStore(),
        spec=seam.spec,
    )
    return SimpleNamespace(deps=deps, tool_call_id=call_id)


@pytest.fixture
def engine_for_allowlist(seam, monkeypatch):
    """The allowlist read of a save, without a launched worker runtime."""
    async def allowlist(tenant_id: str) -> Allowlist:
        return Allowlist(tools=(AllowlistTool(id="workflow.return", title="Return", description="Return"),))

    monkeypatch.setattr(management, "_allowlist", allowlist)


async def call(seam, name: str, args: dict[str, Any], call_id: str | None = None, store: Any = None) -> Any:
    toolset = management.WorkflowManagementToolset()
    ctx = ctx_for(seam, call_id or uuid.uuid4().hex, store)
    tool = (await toolset.get_tools(ctx))[f"workflows__{name}"]
    return await toolset.call_tool(tool.tool_def.name, args, ctx, tool)


def test_only_a_spec_with_the_capability_gets_the_tools():
    assert management.management_toolset_for_run(AgentSpec.model_validate(bot_spec(tools=("clock.now",)))) is None
    assert management.management_toolset_for_run(AgentSpec.model_validate(bot_spec())) is not None


def test_the_capability_is_a_registered_tool():
    registry = ToolRegistry()
    register_platform_tools(registry)
    assert registry.get_declaration("workflows.manage").side_effect is False


@pytest.mark.asyncio
async def test_the_toolset_offers_one_tool_per_reserved_name(seam):
    tools = await management.WorkflowManagementToolset().get_tools(ctx_for(seam))
    assert set(tools) | {"workflows__manage"} == set(WORKFLOW_MANAGEMENT_TOOL_NAMES)
    schema = tools["workflows__save_draft"].tool_def.parameters_json_schema
    assert {"spec", "workflow_id", "confirm"} <= set(schema["properties"])
    publish = tools["workflows__publish"].tool_def.parameters_json_schema
    assert publish["properties"]["publish_agents"]["default"] is False and publish["required"] == ["workflow_id"]
    assert all(t.tool_def.kind == "function" for t in tools.values())  # the gate is per call, not per tool


@pytest.mark.asyncio
async def test_a_draft_is_compiled_saved_once_and_read_back(seam, engine_for_allowlist):
    store = InMemorySideEffectStore()
    saved = await call(seam, "save_draft", {"spec": DRAFT}, "save_1", store)
    again = await call(seam, "save_draft", {"spec": DRAFT}, "save_1", store)  # a replayed call
    assert saved["status"] == "draft" and again == saved
    listed = await call(seam, "list", {})
    assert [(w["id"], w["mine"]) for w in listed["workflows"]] == [(saved["id"], True)]
    got = await call(seam, "get", {"workflow_id": saved["id"]})
    assert got["draft_spec"]["steps"][0]["tool_id"] == "workflow.return"


@pytest.mark.asyncio
async def test_failures_are_read_through_the_api_without_a_side_effect(seam, engine_for_allowlist):
    store = InMemorySideEffectStore()
    saved = await call(seam, "save_draft", {"spec": DRAFT}, store=store)
    found = await call(seam, "runs", {"workflow_id": saved["id"]}, "read_1", store)
    assert found["runs"] == [] and found["summary"]["consecutive_failures"] == 0
    missing = await call(seam, "run_detail", {"run_id": str(uuid.uuid4())}, "read_2", store)
    assert missing["error"]["code"] == "not_found"
    assert seam.world.sql(
        "SELECT count(*) FROM audit_log WHERE tenant_id = :t AND action LIKE 'agent_workflow.run%'", t=seam.tenant
    )[0][0] == 0


@pytest.mark.asyncio
async def test_a_draft_the_allowlist_does_not_offer_is_refused_before_the_api(seam, engine_for_allowlist):
    bad = {"name": "x", "steps": [{"id": "a", "kind": "tool", "tool": "http.request", "params": {}}]}
    refused = await call(seam, "save_draft", {"spec": bad})
    assert refused["error"]["code"] == "tool_not_allowed"
    assert (await call(seam, "list", {}))["workflows"] == []


@pytest.mark.asyncio
async def test_the_api_refusal_reaches_the_model_with_its_code(seam, engine_for_allowlist):
    saved = await call(seam, "save_draft", {"spec": DRAFT})
    refused = await call(seam, "publish", {"workflow_id": saved["id"]})  # no approval card was ever decided
    assert refused["error"]["code"] == "approval_required"
    assert (await call(seam, "get", {"workflow_id": str(uuid.uuid4())}))["error"]["code"] == "not_found"


@pytest.mark.asyncio
async def test_without_the_api_url_the_tools_say_so(seam, monkeypatch):
    monkeypatch.delenv("EAP_API_INTERNAL_URL")
    assert (await call(seam, "list", {}))["error"]["code"] == "management_unavailable"


# ------------------------------------------------------------------------------- the durable run


def start(seam, worker, client, tool: str, args: dict[str, Any], agent_id: str | None = None,
          bot: dict[str, Any] | None = None) -> uuid.UUID:
    """What the API does for a person's turn: the run row naming them, then the hand-off."""
    run_id = uuid.uuid4()
    agent_id = agent_id or seam.agent_id
    prompt = json.dumps({"tool": f"workflows__{tool}", "args": args})
    worker.run_store.create_run(seam.tenant, uuid.UUID(agent_id), 1, prompt, run_id, actor=ALICE)
    return enqueue_run(client, worker.run_store, tenant_id=seam.tenant, spec=bot or bot_spec(), input_text=prompt,
                       app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(agent_id), create_row=False)


def live_run(seam, agent_id: str | None = None) -> str:
    """A run row of a person's turn that no worker drives: set-up calls the API with its token."""
    run_id = uuid.uuid4()
    RunStore(seam.world.app.state.database_engine).create_run(
        seam.tenant, uuid.UUID(agent_id or seam.agent_id), 1, "hi", run_id, actor=ALICE)
    return str(run_id)


def drafted(seam, steps: dict[str, Any] = DRAFT, workflow_id: str | None = None, agent_id: str | None = None) -> str:
    """A draft the agent saved (compiled as the tool compiles it)."""
    allowlist = Allowlist(tools=tuple(AllowlistTool(id=t, title=t, description=t) for t in ("workflow.return", "tickets.create")))
    spec = compile_workflow(ArchitectWorkflowSpec.model_validate(steps), allowlist).model_dump(mode="json")
    args = {"spec": spec, **({"workflow_id": workflow_id} if workflow_id else {})}
    saved = asyncio.run(management.call_api(seam.tenant, live_run(seam, agent_id), "save_draft", args, uuid.uuid4().hex))
    assert saved.get("status") == "draft", saved
    return saved["id"]


def published(seam, worker, workflow_id: str, agent_id: str | None = None) -> None:
    """A publish a person approved, without a durable run: the assessment, the card, the decision, the call."""
    run_id, call_id, args = live_run(seam, agent_id), uuid.uuid4().hex, {"workflow_id": workflow_id}
    asyncio.run(management.call_api(seam.tenant, run_id, "publish/assess", args, call_id))
    worker.event_log.append_approval_waiting(seam.tenant, run_id, "tool", call_id, {
        "tool_call_id": call_id, "tool_name": "workflows__publish", "args": args, "workflow_id": run_id,
        "deadline": "2099-01-01T00:00:00+00:00"})
    worker.event_log.append_tool_decision(
        seam.tenant, run_id, call_id, "tool_approved", {"tool_call_id": call_id, "decided_by": "alice"})
    done = asyncio.run(management.call_api(seam.tenant, run_id, "publish", args, call_id))
    assert done.get("status") == "published", done


@pytest.fixture
def durable(seam, worker, client, monkeypatch):
    """One management call as a durable run of the worker."""
    monkeypatch.setenv("EAP_APPROVAL_POLL_SECONDS", "0.3")

    def run(tool: str, args: dict[str, Any], **kw: Any) -> uuid.UUID:
        return start(seam, worker, client, tool, args, **kw)

    return run


def versions(seam, wid: str) -> int:
    return seam.world.sql("SELECT count(*) FROM workflow_versions WHERE workflow_id = :w", w=wid)[0][0]


def asked(worker, run_id: uuid.UUID) -> list[dict[str, Any]]:
    return [d for _s, _k, type_, d in event_rows(worker.engine, run_id) if type_ == "tool_approval_waiting"]


def finish(seam, worker, run_id: uuid.UUID) -> dict[str, Any]:
    run = wait_terminal(worker.run_store, seam.tenant, run_id)
    assert run["status"] == "completed", run["error"]
    return run


def test_publish_interrupts_the_run_and_publishes_after_approval(seam, durable, worker, client):
    wid = drafted(seam)
    run_id = durable("publish", {"workflow_id": wid})
    (card,) = wait_waiting(worker, run_id)
    assert card["tool_name"] == "workflows__publish" and card["args"] == {"workflow_id": wid}
    assert "Publish workflow 'Routine' as version 1" in card["summary"]
    assert "asks before every change" in card["summary"]
    assert versions(seam, wid) == 0
    assert decide(worker, client, seam.tenant, run_id, card["tool_call_id"]) == "created"
    run = finish(seam, worker, run_id)
    assert "outcome=success" in run["output"] and "published" in run["output"], run["output"]
    assert versions(seam, wid) == 1
    kept = AgentSupervisionStore(worker.engine).assessment(seam.tenant, str(run_id), card["tool_call_id"])
    assert kept is not None and kept.needs_approval
    audit = seam.world.sql(
        "SELECT outcome, run_id FROM audit_log WHERE tenant_id = :t AND action = 'agent_workflow.publish'", t=seam.tenant)
    assert [tuple(r) for r in audit] == [("success", str(run_id))]


def test_a_denied_publish_publishes_nothing(seam, durable, worker, client):
    wid = drafted(seam)
    run_id = durable("publish", {"workflow_id": wid})
    (card,) = wait_waiting(worker, run_id)
    decide(worker, client, seam.tenant, run_id, card["tool_call_id"], approve=False, comment="not yet")
    assert "outcome=denied" in finish(seam, worker, run_id)["output"]
    assert versions(seam, wid) == 0


def trusted_bot(seam) -> dict[str, Any]:
    spec = bot_spec(supervision={"change_approval": "first_publish"})
    return {"agent_id": seam.world.publish_agent(seam.headers, spec), "bot": spec}


def test_first_publish_applies_a_later_edit_without_a_card(seam, durable, worker, client):
    kw = trusted_bot(seam)
    wid = drafted(seam, agent_id=kw["agent_id"])
    published(seam, worker, wid, kw["agent_id"])
    drafted(seam, EDITED, wid, kw["agent_id"])
    run_id = durable("publish", {"workflow_id": wid}, **kw)
    finish(seam, worker, run_id)
    assert asked(worker, run_id) == [] and versions(seam, wid) == 2


def test_a_wider_edit_interrupts_under_first_publish(seam, durable, worker, client):
    kw = trusted_bot(seam)
    wid = drafted(seam, agent_id=kw["agent_id"])
    published(seam, worker, wid, kw["agent_id"])
    wider = {"name": "Routine", "steps": [{
        "id": "post", "kind": "tool", "tool": "tickets.create", "params": {"title": "t", "body": "b"}}]}
    drafted(seam, wider, wid, kw["agent_id"])
    run_id = durable("publish", {"workflow_id": wid}, **kw)
    (card,) = wait_waiting(worker, run_id)
    assert "uses a new tool: tickets.create" in card["summary"]
    assert versions(seam, wid) == 1
    decide(worker, client, seam.tenant, run_id, card["tool_call_id"])
    finish(seam, worker, run_id)
    assert versions(seam, wid) == 2


def schedules_of(seam) -> list[tuple[str, bool]]:
    return [(str(r[0]), r[1]) for r in seam.world.sql(
        "SELECT id, active FROM workflow_schedules WHERE tenant_id = :t", t=seam.tenant)]


def test_creating_a_schedule_interrupts_the_run(seam, durable, worker, client):
    wid = drafted(seam)
    published(seam, worker, wid)
    run_id = durable("schedule_create", {"workflow_id": wid, "name": "daily", "cron": "0 9 * * *",
                                         "input": {"input": "go"}})
    (card,) = wait_waiting(worker, run_id)
    assert "Create schedule 'daily'" in card["summary"] and schedules_of(seam) == []
    decide(worker, client, seam.tenant, run_id, card["tool_call_id"])
    finish(seam, worker, run_id)
    assert [active for _id, active in schedules_of(seam)] == [True]


def a_schedule(seam, workflow_id: str) -> str:
    with seam.world.rest() as c:
        made = c.post(f"/workflows/{workflow_id}/schedules", headers=seam.headers,
                      json={"name": "daily", "cron": "0 9 * * *", "input": {"input": "go"}})
    assert made.status_code == 201, made.text
    return made.json()["id"]


def test_pausing_does_not_interrupt_and_resuming_does(seam, durable, worker, client):
    wid = drafted(seam)
    published(seam, worker, wid)
    sid = a_schedule(seam, wid)
    pause = durable("schedule_pause", {"schedule_id": sid})
    finish(seam, worker, pause)
    assert asked(worker, pause) == [] and schedules_of(seam) == [(sid, False)]
    resume = durable("schedule_resume", {"schedule_id": sid})
    (card,) = wait_waiting(worker, resume)
    assert card["tool_name"] == "workflows__schedule_resume" and schedules_of(seam) == [(sid, False)]
    decide(worker, client, seam.tenant, resume, card["tool_call_id"])
    finish(seam, worker, resume)
    assert schedules_of(seam) == [(sid, True)]


def test_deleting_a_schedule_does_not_interrupt(seam, durable, worker, client):
    wid = drafted(seam)
    published(seam, worker, wid)
    sid = a_schedule(seam, wid)
    run_id = durable("schedule_delete", {"schedule_id": sid})
    finish(seam, worker, run_id)
    assert asked(worker, run_id) == [] and schedules_of(seam) == []


def test_publish_with_draft_agents_interrupts_and_a_run_uses_the_published_agent(seam, durable, worker, client):
    """`publish_agents` through a durable run: the card names the agent; after the approval the agent and the workflow
    are published, and a run of that version runs the agent's new version."""
    with seam.world.rest() as c:
        agent = {"name": "Writer", "instructions": "Write.", "model": {"provider": "test", "name": "echo"}}
        made = c.post("/agents", json={"spec": agent}, headers=seam.headers)
        assert made.status_code == 201, made.text
        writer = made.json()["id"]
        spec = {"name": "Digest", "input_schema": {"type": "object", "properties": {}}, "start": "write",
                "steps": [{"id": "write", "type": "agent", "agent_id": writer, "input": {"p": "write"}}]}
        made = c.post("/workflows", json={"spec": spec}, headers=seam.headers)
        assert made.status_code == 201, made.text
        wid = made.json()["id"]
    args = {"workflow_id": wid, "publish_agents": True}
    run_id = durable("publish", args)
    (card,) = wait_waiting(worker, run_id)
    assert card["args"] == args
    assert "publishes a draft agent: 'Writer'" in card["summary"] and "model test:echo" in card["summary"]
    assert versions(seam, wid) == 0
    assert decide(worker, client, seam.tenant, run_id, card["tool_call_id"]) == "created"
    run = finish(seam, worker, run_id)
    assert "outcome=success" in run["output"] and "published_agents" in run["output"], run["output"]
    assert versions(seam, wid) == 1

    version_id = str(seam.world.sql("SELECT id FROM workflow_versions WHERE workflow_id = :w", w=wid)[0][0])
    started = enqueue_workflow_run(
        client, worker.run_store, tenant_id=seam.tenant, workflow_id=wid, version_id=version_id, input_value={},
        app_version=APP_VERSION)
    finish(seam, worker, started)
    used = seam.world.sql("SELECT agent_id, agent_version FROM runs WHERE parent_run_id = :r", r=str(started))
    assert [(str(r[0]), r[1]) for r in used] == [(writer, 1)]


# ------------------------------------------------------------------------------- a lost answer


class LostAfterSending(httpx2.AsyncHTTPTransport):
    """The API handles the request; its answer never arrives."""

    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        if request.url.path.endswith("/assess"):  # asking whether to show a card changes nothing
            return response
        await response.aread()
        raise httpx2.ReadError("connection lost")


def lose_answers(monkeypatch) -> None:
    monkeypatch.setattr(management, "_client_factory", lambda url: httpx2.AsyncClient(
        base_url=url, transport=LostAfterSending(), trust_env=False))


def api_is_down(monkeypatch) -> None:
    monkeypatch.setenv("EAP_API_INTERNAL_URL", f"http://127.0.0.1:{refusing_port()}")


def runs_of(seam, wid: str) -> int:
    return seam.world.sql(
        "SELECT count(*) FROM runs WHERE tenant_id = :t AND workflow_id = :w AND kind = 'workflow'",
        t=seam.tenant, w=wid)[0][0]


@pytest.fixture
def live_workflow(seam, worker):
    wid = drafted(seam)
    published(seam, worker, wid)
    return wid


@pytest.mark.asyncio
async def test_run_now_whose_answer_is_lost_is_an_unknown_outcome(seam, live_workflow, monkeypatch):
    lose_answers(monkeypatch)
    store = InMemorySideEffectStore()
    args = {"workflow_id": live_workflow, "input": {"input": "hi"}}
    with pytest.raises(SideEffectOutcomeUnknown):
        await call(seam, "run_now", args, "now_1", store)
    with pytest.raises(SideEffectOutcomeUnknown):  # a replay of the call sends nothing
        await call(seam, "run_now", args, "now_1", store)
    assert runs_of(seam, live_workflow) == 1


@pytest.mark.asyncio
async def test_run_now_that_was_never_sent_is_an_ordinary_error(seam, live_workflow, monkeypatch):
    api_is_down(monkeypatch)
    refused = await call(seam, "run_now", {"workflow_id": live_workflow, "input": {"input": "hi"}})
    assert refused["error"]["code"] == "management_unavailable" and "not sent" in refused["error"]["message"]


@pytest.mark.parametrize("action", ["save_draft", "schedule_pause"])
@pytest.mark.asyncio
async def test_a_write_the_api_recognises_keeps_an_ordinary_result(seam, engine_for_allowlist, monkeypatch, action):
    lose_answers(monkeypatch)
    args = {"spec": DRAFT} if action == "save_draft" else {"schedule_id": str(uuid.uuid4())}
    result = await call(seam, action, args)
    assert result["error"]["code"] == "management_unavailable"


def test_a_run_that_loses_the_answer_of_run_now_needs_attention_and_the_conversation_goes_on(
    seam, durable, worker, client, live_workflow, monkeypatch
):
    lose_answers(monkeypatch)
    conversation = worker.run_store.create_conversation(seam.tenant, uuid.UUID(seam.agent_id))[0]["id"]

    def turn(n: int, prompt: str) -> uuid.UUID:
        run_id = uuid.uuid4()
        worker.run_store.create_turn(seam.tenant, conversation, n, prompt, run_id, actor=ALICE)
        return enqueue_run(client, worker.run_store, tenant_id=seam.tenant, spec=bot_spec(), input_text=prompt,
                           app_version=APP_VERSION, run_id=run_id, agent_id=uuid.UUID(seam.agent_id), create_row=False)

    first = turn(1, json.dumps({"tool": "workflows__run_now", "args": {"workflow_id": live_workflow, "input": {"input": "hi"}}}))
    run = wait_terminal(worker.run_store, seam.tenant, first)
    assert run["status"] == "needs_attention", run
    assert runs_of(seam, live_workflow) == 1
    second = turn(2, json.dumps({"tool": "workflows__list", "args": {}}))
    assert finish(seam, worker, second)["output"]
