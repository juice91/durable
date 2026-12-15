"""A connected chat product's Architect starts a published workflow, and creates or changes a schedule, after approval (docs/mcp-control.md, "Connect an
OAuth client"), end to end: a real OAuth connection, the in-process worker and the real API over HTTP (a uvicorn
thread), which the worker's `control__*` bridge calls with a run token. The Architect's model is the scripted
`test:approval` (it calls the tool named in the prompt JSON).

Also what that run's model is offered: of the changing control tools only the start and the schedule, and none for a run whose key holds
neither `architect` nor `manage`, so no card is raised that cannot succeed. The same for the Architect's MCP server
changes: they need `manage`, so a connection's call raises no card and the model reads that they are made in Studio."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "api"))

from api_tests.mcp_control_helpers import secrets_key  # noqa: E402,F401 - fixture
from api_tests.mcp_runtime_helpers import make_entry  # noqa: E402
from api_tests.test_mcp_oauth_flow import connect, oauth_world  # noqa: E402,F401 - fixture
from eap_runtime import InMemorySideEffectStore
from eap_run_store import ApiKeyStore, RunActor, RunStore
from eap_run_store.run_tokens import mint_run_token, signing_key
from eap_schemas.architect_seed import architect_agent_spec
from eap_worker import control_bridge as bridge
from worker_tests.conftest import APP_VERSION, DBOS_DB_URL, event_rows, wait_terminal
from worker_tests.test_tool_approval import wait_waiting

START = "control__workflow_run_start"
SCHEDULE = "control__workflow_schedule_set"


@pytest.fixture
def chat(worker, client, worker_settings, oauth_world, secrets_key, monkeypatch):  # noqa: F811
    """An editor's connection, the built-in Architect with its real spec on the scripted model, the API launching onto the
    worker and the worker's bridge pointed at the API."""
    from eap_api.launcher import DBOSRunLauncher, LauncherSettings, get_run_launcher

    w = oauth_world
    launcher = DBOSRunLauncher(
        LauncherSettings(DBOS_DB_URL, worker_settings.dbos_system_schema, APP_VERSION), client=client)
    w.world.app.dependency_overrides[get_run_launcher] = lambda: launcher
    monkeypatch.setenv(bridge.API_URL_ENV, w.world.base)
    bridge.reset_cache()
    helper = w.world.publish_agent(w.person)
    spec = json.dumps(architect_agent_spec("test:approval").model_dump(mode="json"))
    w.world.sql("UPDATE agent_versions SET spec = CAST(:s AS jsonb) WHERE agent_id = :a", s=spec, a=w.architect_id)
    access = connect(w)[0]["access_token"]
    yield SimpleNamespace(w=w, world=w.world, tenant=w.tenant, access=access, helper=helper, worker=worker)
    bridge.reset_cache()
    for table in ("pending_approvals", "side_effects", "execution_events", "workflow_versions", "workflows"):
        try:
            w.world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=w.tenant)
        except Exception:  # noqa: BLE001 - cleanup only
            pass


def echo_workflow(chat) -> str:
    return chat.world.publish_workflow(chat.w.person, chat.helper)


def approval_workflow(chat) -> str:
    spec = {
        "name": "Ask first",
        "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "start": "check_gate",
        "steps": [{"id": "check_gate", "type": "approval", "prompt": "OK?", "timeout_hours": 1}],
    }
    with chat.world.rest() as c:
        r = c.post("/workflows", json={"spec": spec}, headers=chat.w.person)
        assert r.status_code == 201, r.text
        workflow_id = r.json()["id"]
        assert c.post(f"/workflows/{workflow_id}/versions", headers=chat.w.person).status_code == 201
    return workflow_id


def ask(chat, tool: str, args: dict[str, Any], token: str | None = None) -> dict[str, Any]:
    """One `agent.chat` turn of the connection (or of `token`'s caller) in which the Architect calls `tool`."""
    turn = chat.world.call(token or chat.access, "agent.chat", {
        "agent_id": chat.w.architect_id, "message": json.dumps({"tool": tool, "args": args}), "wait_seconds": 90})
    assert not turn.is_error, turn.data
    return turn.data


def finish(chat, run_id: str) -> dict[str, Any]:
    run = wait_terminal(chat.worker.run_store, chat.tenant, uuid.UUID(str(run_id)), timeout=60)
    assert run["status"] == "completed", run["error"]
    return run


def workflow_runs(chat) -> list[str]:
    return [str(r[0]) for r in chat.world.sql(
        "SELECT id FROM runs WHERE tenant_id = :t AND kind = 'workflow'", t=chat.tenant)]


@pytest.mark.parametrize("approver", ["the_connection", "a_person_in_studio"])
def test_the_architect_starts_the_workflow_once_the_card_is_approved(chat, approver):
    workflow_id = echo_workflow(chat)
    # The model invents a run_id that is no UUID: it is not part of the tool the model sees, and is not sent.
    turn = ask(chat, START, {"workflow_id": workflow_id, "input": {"q": "go"}, "run_id": "morning-run"})
    assert turn["display_status"] == "waiting_approval", turn
    (card,) = turn["pending_approvals"]
    assert card["tool_name"] == START and workflow_runs(chat) == []
    if approver == "the_connection":
        done = chat.world.call(chat.access, "approvals.decide", {
            "run_id": turn["run_id"], "kind": "tool", "key": card["approval_key"], "decision": "approve"})
        assert not done.is_error, done.data
    else:
        with chat.world.rest() as c:
            r = c.post(f"/runs/{turn['run_id']}/tool-approvals/{card['approval_key']}/approve", json={},
                       headers=chat.w.person)
        assert r.status_code == 200, r.text
    answered = finish(chat, turn["run_id"])
    assert answered["output"].startswith(f"Tool {START} outcome=success"), answered["output"]
    (started,) = workflow_runs(chat)
    assert started in answered["output"]
    waited = chat.world.call(chat.access, "workflow.run.wait", {"run_id": started, "timeout_seconds": 60})
    assert waited.data["status"] == "completed" and waited.data["done"], waited.data
    report = chat.world.call(chat.access, "workflow.run.result", {"run_id": started})
    assert not report.is_error and "go" in report.data["output"], report.data


def test_a_card_of_the_started_workflow_is_decided_by_a_person(chat):
    workflow_id = approval_workflow(chat)
    turn = ask(chat, START, {"workflow_id": workflow_id, "input": {"q": "go"}})
    (card,) = turn["pending_approvals"]
    assert not chat.world.call(chat.access, "approvals.decide", {
        "run_id": turn["run_id"], "kind": "tool", "key": card["approval_key"], "decision": "approve"}).is_error
    finish(chat, turn["run_id"])
    (started,) = workflow_runs(chat)
    waited = chat.world.call(chat.access, "workflow.run.wait", {"run_id": started, "timeout_seconds": 60})
    assert waited.data["status"] != "completed" and waited.data["done"], waited.data
    refused = chat.world.call(chat.access, "approvals.decide", {
        "run_id": started, "kind": "step", "key": "check_gate", "decision": "approve"})
    assert refused.error["code"] == "approval_needs_person", refused.data
    assert "Open it in Studio: " in refused.error["message"]
    with chat.world.rest() as c:
        r = c.post(f"/workflows/runs/{started}/steps/check_gate/approve", json={}, headers=chat.w.person)
    assert r.status_code == 200, r.text
    finish(chat, started)


@pytest.mark.parametrize("tool,args", [
    ("control__workflow_publish", {"workflow_id": "w"}),
    ("control__workflow_run_cancel", {"run_id": "r"}),
    ("control__kb_create", {"name": "n", "embedding_model": "m"}),
])
def test_no_card_for_a_change_the_connections_architect_may_not_make(chat, tool, args):
    turn = ask(chat, tool, args)
    assert turn["done"] and turn["pending_approvals"] == [], turn
    assert not [t for _s, _k, t, _d in event_rows(chat.worker.engine, turn["run_id"]) if t == "tool_approval_waiting"]


# ------------------------------------------------------------------------------------------ schedules


def new_schedule(chat, workflow_id: str, **body) -> str:
    """A schedule a person made in Studio: `daily`, 09:00 Taipei, input `{"q": "old"}`."""
    spec = {"name": "daily", "cron": "0 9 * * *", "timezone": "Asia/Taipei", "input": {"q": "old"}, **body}
    with chat.world.rest() as c:
        made = c.post(f"/workflows/{workflow_id}/schedules", json=spec, headers=chat.w.person)
    assert made.status_code == 201, made.text
    return made.json()["id"]


def stored_schedules(chat) -> list[tuple]:
    return [tuple(r) for r in chat.world.sql(
        "SELECT name, cron, timezone, input, active FROM workflow_schedules WHERE tenant_id = :t ORDER BY name",
        t=chat.tenant)]


@pytest.mark.parametrize("what", ["change", "create"])
def test_the_architect_sets_a_schedule_once_the_card_is_approved(chat, what):
    workflow_id = echo_workflow(chat)
    if what == "change":
        args = {"workflow_id": workflow_id, "schedule_id": new_schedule(chat, workflow_id), "input": {"q": "new"}}
        said = ('Change schedule `daily` of workflow `Echo flow`: input `{"q":"old"}` -> `{"q":"new"}`. '
                "It is active afterwards and starts runs by itself.")
        after = ("daily", "0 9 * * *", "Asia/Taipei", {"q": "new"}, True)
    else:
        args = {"workflow_id": workflow_id, "name": "weekly", "cron": "0 8 * * 1", "input": {"q": "hi"}}
        said = ('Create schedule `weekly` of workflow `Echo flow`: cron `0 8 * * 1`, timezone `UTC`, '
                'input `{"q":"hi"}`. It is active and starts runs by itself.')
        after = ("weekly", "0 8 * * 1", "UTC", {"q": "hi"}, True)
    before = stored_schedules(chat)
    turn = ask(chat, SCHEDULE, args)
    assert turn["display_status"] == "waiting_approval", turn
    (card,) = turn["pending_approvals"]
    assert card["tool_name"] == SCHEDULE and stored_schedules(chat) == before
    (waiting_card,) = chat.world.call(chat.access, "approvals.show", {"run_id": turn["run_id"]}).data["items"]
    assert waiting_card["text"] == said, waiting_card
    done = chat.world.call(chat.access, "approvals.decide", {
        "run_id": turn["run_id"], "kind": "tool", "key": card["approval_key"], "decision": "approve"})
    assert not done.is_error, done.data
    answered = finish(chat, turn["run_id"])
    assert answered["output"].startswith(f"Tool {SCHEDULE} outcome=success"), answered["output"]
    assert stored_schedules(chat) == [after]


def test_the_schedule_card_says_what_changes(chat):
    workflow_id = echo_workflow(chat)
    sid = new_schedule(chat, workflow_id)

    def say(tenant: str | None = None, **args) -> str | None:
        return bridge.schedule_set_summary(
            chat.worker.engine, tenant or chat.tenant, {"workflow_id": workflow_id, **args})

    head = "Change schedule `daily` of workflow `Echo flow`: "
    active = " It is active afterwards and starts runs by itself."
    paused = " It is paused afterwards and starts no runs until it is resumed."
    old = 'input `{"q":"old"}` -> '
    assert say(schedule_id=sid, input={"dry": True}) == head + old + '`{"dry":true}`.' + active
    assert say(schedule_id=sid, input={}) == head + old + "`{}`." + active
    assert say(schedule_id=sid, cron="30 7 * * *", input=None) == head + "cron `0 9 * * *` -> `30 7 * * *`." + active
    assert say(schedule_id=sid, timezone="UTC") == head + "timezone `Asia/Taipei` -> `UTC`." + active
    assert say(schedule_id=sid, name="nightly", active=False) == (
        head + "name `daily` -> `nightly`; active `true` -> `false`." + paused)
    # What the tool reads as false is announced as false.
    assert say(schedule_id=sid, active="false") == head + "active `true` -> `false`." + paused
    assert say(schedule_id=sid) == head + "no field changes." + active
    # A create ignores `active`, and `{}` is what it stores when no input is given.
    assert say(name="n", cron="0 1 * * *", active=False) == (
        "Create schedule `n` of workflow `Echo flow`: cron `0 1 * * *`, timezone `UTC`, input `{}`. "
        "It is active and starts runs by itself.")

    long = say(schedule_id=sid, input={"text": "x" * 2000})
    assert long.endswith("x` (cut; 2011 characters in all)." + active), long
    assert len(long) < 900

    hostile = "a`b\n\u202ec"
    for text in (say(schedule_id=sid, name=hostile, cron=hostile, timezone=hostile, input={hostile: hostile}),
                 say(name=hostile, cron=hostile, timezone=hostile, input={"q": hostile})):
        assert "\n" not in text and "\u202e" not in text, text
        assert "a\\u0060b\\n\\u202ec" in text, text
        assert text.count("`") % 2 == 0 and "a`b" not in text, text

    chat.world.sql("UPDATE workflow_schedules SET input = CAST(:i AS jsonb), active = false WHERE id = :s",
                   i='{"q": "old", "api_key": "plain-fake-value", "auth": "secret:tok"}', s=sid)
    masked = say(schedule_id=sid, input={"q": "new"})
    assert "plain-fake-value" not in masked and "secret:tok" not in masked, masked
    assert '"api_key":"[REDACTED]"' in masked and masked.endswith(paused), masked

    # No schedule of this workflow and tenant: the generic summary stands.
    elsewhere = new_schedule(chat, echo_workflow(chat), name="other")
    assert say(schedule_id=elsewhere, cron="0 1 * * *") is None
    assert say(schedule_id=str(uuid.uuid4()), cron="0 1 * * *") is None
    assert say(schedule_id="nightly", cron="0 1 * * *") is None
    assert say(tenant="nobody", schedule_id=sid, cron="0 1 * * *") is None
    assert say(cron="0 1 * * *") is None  # a create with no name is refused by the tool


# ------------------------------------------------------------------------------------------ MCP server changes

MCP_CHANGES = ("architect__install_mcp_server", "architect__connect_mcp_server", "architect__set_mcp_server_state")
MCP_URL = "https://mcp.example.com/mcp"


def mcp_change(chat, tool: str) -> dict[str, Any]:
    """Arguments of `tool` that nothing but the caller's rights would refuse."""
    if tool == "architect__connect_mcp_server":
        return {"name": "two", "url": MCP_URL}
    if tool == "architect__set_mcp_server_state":
        with chat.world.rest() as c:
            r = c.post("/mcp-servers", json={"name": "docs", "url": MCP_URL}, headers=chat.w.person)
        assert r.status_code == 201, r.text
        return {"server": "docs", "action": "disable"}
    entry = make_entry()
    chat.world.seed(entry)
    return {"catalog_name": entry.name, "version": entry.version, "env": {"API_TOKEN": "secret:tok"}}


@pytest.mark.parametrize("tool", MCP_CHANGES)
def test_a_connections_mcp_server_change_is_sent_to_studio_without_a_card(chat, tool):
    turn = ask(chat, tool, mcp_change(chat, tool))
    assert turn["done"] and turn["pending_approvals"] == [], turn
    assert not [t for _s, _k, t, _d in event_rows(chat.worker.engine, turn["run_id"]) if t == "tool_approval_waiting"]
    output = finish(chat, turn["run_id"])["output"]
    assert "would_be_refused" in output and "in Studio, not from this chat" in output, output


@pytest.mark.parametrize("starter", ["a_person", "a_manage_key"])
@pytest.mark.parametrize("tool", MCP_CHANGES)
def test_a_persons_and_a_manage_keys_mcp_server_change_waits_on_its_card(chat, tool, starter):
    if starter == "a_person":
        token = chat.w.person["Authorization"].removeprefix("Bearer ")
    else:
        token = chat.world.make_key(chat.w.person, scopes=["mcp", "manage"])
    turn = ask(chat, tool, mcp_change(chat, tool), token)
    assert turn["display_status"] == "waiting_approval", turn
    (card,) = turn["pending_approvals"]
    assert card["tool_name"] == tool
    with chat.world.rest() as c:
        r = c.post(f"/runs/{turn['run_id']}/tool-approvals/{card['approval_key']}/deny", json={},
                   headers=chat.w.person)
    assert r.status_code == 200, r.text
    finish(chat, turn["run_id"])


# --------------------------------------------------------------------------------- what the model is offered


def architect_run(chat, scopes: list[str] | None) -> str:
    """A live Architect run: one a key with `scopes` started, or with None one a person started."""
    run_id = uuid.uuid4()
    if scopes is None:
        actor = RunActor(kind="user", subject="zitadel:ada", on_behalf_of="zitadel:ada", roles=("editor",))
    else:
        key = ApiKeyStore(chat.worker.engine).create(chat.tenant, name="k", created_by="test", scopes=scopes)
        actor = RunActor(kind="api_key", subject=key.record.id, key_id=key.record.id)
    RunStore(chat.worker.engine).create_run(
        chat.tenant, uuid.UUID(chat.w.architect_id), 1, "hi", run_id, actor=actor)
    return str(run_id)


def offered(chat, run_id: str) -> dict[str, Any]:
    deps = SimpleNamespace(tenant_id=chat.tenant, run_id=uuid.UUID(run_id), side_effects=InMemorySideEffectStore())
    return asyncio.run(bridge.ControlToolset().get_tools(SimpleNamespace(deps=deps, tool_call_id="c")))


def gated(tools: dict[str, Any]) -> set[str]:
    return {name for name, tool in tools.items() if tool.tool_def.kind == "unapproved"}


def test_each_run_is_offered_its_own_tools_whatever_another_run_listed(chat):
    # One process, one cache: a listing made for one run is never handed to another.
    person = offered(chat, architect_run(chat, None))
    connection = offered(chat, architect_run(chat, ["mcp", "architect"]))
    reader = offered(chat, architect_run(chat, ["mcp"]))
    manager = offered(chat, architect_run(chat, ["mcp", "manage"]))
    reads = set(person) - gated(person)
    assert len(gated(person)) > 20 and START in gated(person)
    assert gated(connection) == {START, SCHEDULE} and set(connection) == reads | {START, SCHEDULE}
    assert gated(reader) == set() and set(reader) == reads
    assert set(manager) == set(person)


def test_the_model_is_not_offered_a_run_id_to_invent(chat):
    tools = offered(chat, architect_run(chat, None))
    assert "run_id" not in tools[START].tool_def.parameters_json_schema["properties"]
    assert "run_id" in tools["control__workflow_run_wait"].tool_def.parameters_json_schema["properties"]
