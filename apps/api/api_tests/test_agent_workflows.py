"""Workflow management by any agent (docs/agents/supervision.md): `POST /api/v1/agent-workflows/{action}`, which only a
live run of an agent with `workflows.manage` may call, authorised as the principal of the run, with the approval
policy enforced here, not in a prompt."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from eap_api.deps import iam_of
from eap_iam import Grant, ResourceRef
from eap_run_store import ApiKeyStore, EventLog, RunStore
from eap_run_store.actor import RunActor
from eap_run_store.run_tokens import mint_run_token, signing_key

from .iam_model_engine import ModelServer
from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from eap_schemas.run_options import RunOptions

pytestmark = requires_pg

ALICE = RunActor(kind="user", subject="alice", on_behalf_of="alice", roles=("admin",))


def step(step_id: str = "done", tool: str = "workflow.return", **input: Any) -> dict[str, Any]:
    return {"id": step_id, "type": "tool", "tool_id": tool, "input": input or {"value": "ok"}}


def routine(*steps: dict[str, Any], name: str = "Routine") -> dict[str, Any]:
    steps = steps or (step(),)
    steps = tuple({**s, "next": n["id"]} for s, n in zip(steps, steps[1:])) + (steps[-1],)
    return {"name": name, "input_schema": {"type": "object", "properties": {}}, "start": steps[0]["id"], "steps": list(steps)}


def fetch(step_id: str, url: str) -> dict[str, Any]:
    return step(step_id, "http.request", method="GET", url=url)


BASE = routine(fetch("fetch", "https://api.example.com/a"))
REWORDED = routine(fetch("fetch", "https://api.example.com/b"))
WIDER = routine(fetch("fetch", "https://api.example.com/a"), fetch("more", "https://other.example.net/c"))


@dataclasses.dataclass
class Bot:
    world: Any
    secret: str
    tenant: str
    headers: dict[str, str]
    agent_id: str
    run_id: str

    def token(self, run_id: str | None = None, tenant: str | None = None) -> str:
        return mint_run_token(signing_key(self.secret), tenant or self.tenant, run_id or self.run_id)

    def new_run(self, actor: RunActor | None = ALICE, *, agent_id: str | None = None, **kw: Any) -> str:
        run_id = uuid.uuid4()
        RunStore(self.world.app.state.database_engine).create_run(
            self.tenant, agent_id or self.agent_id, 1, "hi", run_id, actor=actor, **kw)  # type: ignore[arg-type]
        return str(run_id)

    def post(self, path: str, args: dict[str, Any] | None = None, *, call: str | None = None, run_id: str | None = None,
             token: str | None = None):
        with self.world.rest() as c:
            return c.post(f"/agent-workflows/{path}", json={"args": args or {}, "tool_call_id": call},
                          headers={"Authorization": f"Bearer {token or self.token(run_id)}"})

    def ok(self, path: str, args: dict[str, Any] | None = None, **kw: Any) -> Any:
        r = self.post(path, args, **kw)
        assert r.status_code == 200, r.text
        return r.json()["result"]

    def refused(self, path: str, args: dict[str, Any] | None = None, **kw: Any) -> tuple[int, str]:
        r = self.post(path, args, **kw)
        assert r.status_code >= 400, r.text
        body = r.json()
        detail = body.get("detail")
        code = body.get("code") or (detail.get("code") if isinstance(detail, dict) else None)
        return r.status_code, str(code)

    # -- the person's side -------------------------------------------------------------------------------------

    def card(self, action: str, args: dict[str, Any], call: str, run_id: str | None = None) -> None:
        """The approval card the worker opens for a gated call."""
        EventLog(self.world.app.state.database_engine).append_approval_waiting(
            self.tenant, run_id or self.run_id, "tool", call,
            {"tool_call_id": call, "tool_name": f"workflows__{action}", "args": args, "workflow_id": run_id or self.run_id,
             "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()},
        )

    def decide(self, call: str, decision: str = "approve", run_id: str | None = None, headers=None):
        with self.world.rest() as c:
            return c.post(f"/runs/{run_id or self.run_id}/tool-approvals/{call}/{decision}", json={},
                          headers=headers or self.headers)

    def approved(self, action: str, args: dict[str, Any], *, run_id: str | None = None) -> Any:
        """Assess, open the card, approve it as the person, run the action."""
        call = uuid.uuid4().hex
        found = self.ok(f"{action}/assess", args, call=call, run_id=run_id)
        assert found["needs_approval"], found
        self.card(action, args, call, run_id)
        r = self.decide(call, run_id=run_id)
        assert r.status_code == 200, r.text
        return self.ok(action, args, call=call, run_id=run_id)

    def needs(self, action: str, args: dict[str, Any]) -> list[str]:
        found = self.ok(f"{action}/assess", args, call=uuid.uuid4().hex)
        assert found["needs_approval"] == bool(found["reasons"]), found
        return found["reasons"]

    def create(self, spec: dict[str, Any] = BASE) -> str:
        return self.ok("save_draft", {"spec": spec})["id"]

    def audit(self) -> list[tuple[str, str, str | None]]:
        rows = self.world.sql(
            "SELECT action, outcome, resource_id FROM audit_log WHERE tenant_id = :t AND action LIKE 'agent_workflow.%' "
            "ORDER BY at, id", t=self.tenant)
        return [tuple(r) for r in rows]


def make_bot(world, secret: str, supervision: dict[str, Any] | None = None, tools=("workflows.manage",)) -> Bot:  # noqa: F811
    tenant, headers = world.tenant_of()
    spec: dict[str, Any] = {"name": "Bot", "instructions": "Supervise.", "model": {"provider": "test", "name": "echo"},
                            "tools": list(tools)}
    if supervision:
        spec["supervision"] = supervision
    agent_id = world.publish_agent(headers, spec)
    bot = Bot(world, secret, tenant, headers, agent_id, "")
    bot.run_id = bot.new_run()
    return bot


@pytest.fixture
def cleanup(world):  # noqa: F811
    yield
    for t in world.tenants:
        for table in ("agent_workflows", "agent_action_assessments", "audit_log"):
            world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=t)


@pytest.fixture
def bot(world, secrets_key, cleanup):  # noqa: F811
    return make_bot(world, secrets_key)


@pytest.fixture
def trusted(world, secrets_key, cleanup):  # noqa: F811
    return make_bot(world, secrets_key, {"change_approval": "first_publish"})


def publish_by_person(bot: Bot, workflow_id: str) -> None:
    with bot.world.rest() as c:
        r = c.post(f"/workflows/{workflow_id}/versions", headers=bot.headers)
    assert r.status_code == 201, r.text


# ------------------------------------------------------------------------------------------- who may call


def test_only_a_live_run_of_an_agent_with_the_capability_may_call(world, secrets_key, cleanup):  # noqa: F811
    bot = make_bot(world, secrets_key)
    assert bot.ok("list")["workflows"] == []
    plain = make_bot(world, secrets_key, tools=("clock.now",))
    assert plain.refused("list")[0] == 401
    assert bot.refused("list", token="nonsense")[0] == 401
    assert bot.refused("list", token=bot.token(tenant=plain.tenant))[0] == 401  # another tenant's claim of this run
    ended = bot.new_run()
    world.sql("UPDATE runs SET status = 'completed' WHERE id = :r", r=ended)
    assert bot.refused("list", run_id=ended)[0] == 401
    with world.rest() as c:  # a person's bearer is not a run
        assert c.post("/agent-workflows/list", json={"args": {}}, headers=bot.headers).status_code == 401


def test_the_token_opens_nothing_else(bot):
    """The control plane over MCP stays the built-in Architect's: this token is no key there."""
    with bot.world.rest() as c:
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Authorization": f"Bearer {bot.token()}", "Accept": "application/json, text/event-stream"})
        assert r.status_code == 401, r.text
        assert c.get("/workflows", headers={"Authorization": f"Bearer {bot.token()}"}).status_code == 401


def test_another_tenants_workflow_is_not_found(world, secrets_key, cleanup):  # noqa: F811
    mine, theirs = make_bot(world, secrets_key), make_bot(world, secrets_key)
    wid = theirs.create()
    for action, args in (("get", {}), ("validate", {}), ("publish", {}), ("publish/assess", {}), ("run_now", {}),
                         ("save_draft", {"spec": BASE}), ("schedule_list", {}),
                         ("schedule_create", {"name": "n", "cron": "0 9 * * *"})):
        status, _ = mine.refused(action, {**args, "workflow_id": wid}, call="c1")
        assert status == 404, action
    sid = theirs.approved("publish", {"workflow_id": wid}) and theirs.approved(
        "schedule_create", {"workflow_id": wid, "name": "daily", "cron": "0 9 * * *"})["id"]
    for action in ("schedule_pause", "schedule_resume", "schedule_delete"):
        assert mine.refused(action, {"schedule_id": sid}, call="c2")[0] == 404, action
    assert mine.ok("list")["workflows"] == [] and mine.ok("schedule_list")["items"] == []


# ------------------------------------------------------------------------------------------- drafts


def test_drafts_are_free_listed_as_own_and_audited(bot):
    saved = bot.ok("save_draft", {"spec": BASE})
    assert saved["status"] == "draft"
    wid = saved["id"]
    with bot.world.rest() as c:
        theirs = c.post("/workflows", json={"spec": routine(name="By hand")}, headers=bot.headers).json()["id"]
    listed = {w["id"]: w["mine"] for w in bot.ok("list")["workflows"]}
    assert listed == {wid: True, theirs: False}
    assert bot.ok("save_draft", {"workflow_id": wid, "spec": REWORDED})["id"] == wid
    got = bot.ok("get", {"workflow_id": wid})
    assert got["mine"] is True and got["published_version"] is None
    assert got["draft_spec"]["steps"][0]["input"]["url"].endswith("/b")
    checked = bot.ok("validate", {"workflow_id": wid})
    assert checked["valid"] is True and checked["approval"]["needed"] is True
    assert bot.ok("get", {"workflow_id": wid})["published_version"] is None  # validate publishes nothing
    assert ("agent_workflow.save_draft", "success", wid) in bot.audit()


def test_a_draft_someone_else_wrote_is_not_overwritten_without_confirmation(bot):
    with bot.world.rest() as c:
        wid = c.post("/workflows", json={"spec": BASE}, headers=bot.headers).json()["id"]
    asked = bot.ok("save_draft", {"workflow_id": wid, "spec": REWORDED})
    assert asked["status"] == "needs_confirmation"
    assert bot.ok("get", {"workflow_id": wid})["draft_spec"]["steps"][0]["input"]["url"].endswith("/a")
    assert bot.ok("save_draft", {"workflow_id": wid, "spec": REWORDED, "confirm": True})["status"] == "draft"


def test_an_invalid_spec_is_a_refusal(bot):
    status, code = bot.refused("save_draft", {"spec": {"name": "x", "steps": []}})
    assert status == 422, code
    assert bot.refused("get", {"workflow_id": "a\u0000b"})[0] == 422  # what Postgres cannot store


def todo(step_id: str = "open_item", reason: str = "code_node") -> dict[str, Any]:
    return step(step_id, "import.todo", source_node_type="n8n-nodes-base.code", reason=reason)


def test_an_agent_keeps_a_todo_step_and_writes_none(bot):
    assert bot.refused("save_draft", {"spec": routine(fetch("fetch", "https://api.example.com/a"), todo())}) == (
        422, "todo_not_writable")
    assert bot.ok("list")["workflows"] == []  # nothing was created
    with bot.world.rest() as c:  # a person (or an importer) wrote the draft
        held = routine(todo(), step())
        wid = c.post("/workflows", json={"spec": held}, headers=bot.headers).json()["id"]
    kept = {"workflow_id": wid, "confirm": True}
    assert bot.ok("save_draft", {**kept, "spec": {**held, "name": "Renamed"}})["status"] == "draft"
    for spec in (routine(todo(), todo("more"), step()), routine(todo(reason="js_expression"), step())):
        assert bot.refused("save_draft", {**kept, "spec": spec}) == (422, "todo_not_writable")
    assert bot.ok("get", {"workflow_id": wid})["draft_spec"]["name"] == "Renamed"
    assert bot.ok("save_draft", {**kept, "spec": routine(step())})["status"] == "draft"  # replacing it is fine


# ------------------------------------------------------------------------------------------- every_change


def test_publishing_needs_a_recorded_approval(bot):
    wid = bot.create()
    args = {"workflow_id": wid}
    assert bot.refused("publish", args, call="unasked") == (409, "approval_required")
    assert bot.refused("publish", args) == (409, "approval_required")  # no tool call id at all
    call = uuid.uuid4().hex
    bot.ok("publish/assess", args, call=call)
    bot.card("publish", args, call)
    assert bot.refused("publish", args, call=call) == (409, "approval_required")  # waiting is not approved
    assert bot.decide(call, "deny").status_code == 200
    assert bot.refused("publish", args, call=call) == (409, "approval_required")
    version = bot.approved("publish", args)
    assert version["version"] == 1
    stored = bot.world.sql("SELECT created_by, created_via FROM workflow_versions WHERE workflow_id = :w", w=wid)[0]
    assert stored[0] == "alice" and stored[1] == f"agent:{bot.agent_id}:{bot.run_id}"
    assert ("agent_workflow.publish", "denied", wid) in bot.audit()
    assert ("agent_workflow.publish", "success", wid) in bot.audit()


def test_every_change_asks_again_for_a_later_edit(bot):
    wid = bot.create()
    bot.approved("publish", {"workflow_id": wid})
    bot.ok("save_draft", {"workflow_id": wid, "spec": REWORDED})
    assert bot.needs("publish", {"workflow_id": wid})


def test_an_approval_covers_only_the_draft_it_showed(bot):
    wid = bot.create()
    args = {"workflow_id": wid}
    call = uuid.uuid4().hex
    bot.ok("publish/assess", args, call=call)
    bot.card("publish", args, call)
    assert bot.decide(call).status_code == 200
    bot.ok("save_draft", {"workflow_id": wid, "spec": WIDER})
    assert bot.refused("publish", args, call=call) == (409, "changed_since_approval")


def test_an_approval_covers_only_the_call_it_was_for(bot):
    first, second = bot.create(), bot.create(routine(name="Other"))
    call = uuid.uuid4().hex
    bot.ok("publish/assess", {"workflow_id": first}, call=call)
    bot.card("publish", {"workflow_id": first}, call)
    assert bot.decide(call).status_code == 200
    assert bot.refused("publish", {"workflow_id": second}, call=call)[0] == 409
    schedule = {"workflow_id": first, "name": "n", "cron": "0 9 * * *"}
    bot.approved("publish", {"workflow_id": first})
    assert bot.refused("schedule_create", schedule, call=call)[0] == 409


def test_a_publish_of_a_draft_that_moved_on_is_refused(bot):
    from sqlalchemy.orm import Session

    from eap_api.services.errors import Conflict
    from eap_api.services.workflows import WorkflowService

    wid = bot.create()
    with Session(bot.world.app.state.database_engine) as db:
        with pytest.raises(Conflict) as refused:
            WorkflowService(db).publish(bot.tenant, "alice", wid, expected_revision=99)
    assert refused.value.code == "changed_since_approval"
    assert bot.ok("get", {"workflow_id": wid})["published_version"] is None


# ------------------------------------------------------------------------------------------- first_publish


def test_first_publish_asks_once_then_edits_apply(trusted):
    wid = trusted.create()
    assert any("first publish" in r for r in trusted.needs("publish", {"workflow_id": wid}))
    trusted.approved("publish", {"workflow_id": wid})
    trusted.ok("save_draft", {"workflow_id": wid, "spec": REWORDED})
    assert trusted.needs("publish", {"workflow_id": wid}) == []
    version = trusted.ok("publish", {"workflow_id": wid}, call=uuid.uuid4().hex)
    assert version["version"] == 2


def test_a_widening_edit_still_asks_under_first_publish(trusted):
    wid = trusted.create()
    trusted.approved("publish", {"workflow_id": wid})
    trusted.ok("save_draft", {"workflow_id": wid, "spec": WIDER})
    assert trusted.needs("publish", {"workflow_id": wid}) == ["reaches a new host: other.example.net"]
    assert trusted.refused("publish", {"workflow_id": wid}, call=uuid.uuid4().hex) == (409, "approval_required")
    assert trusted.approved("publish", {"workflow_id": wid})["version"] == 2


def test_a_workflow_the_agent_did_not_create_always_asks(trusted):
    with trusted.world.rest() as c:
        wid = c.post("/workflows", json={"spec": BASE}, headers=trusted.headers).json()["id"]
    publish_by_person(trusted, wid)
    trusted.ok("save_draft", {"workflow_id": wid, "spec": REWORDED, "confirm": True})
    assert any("did not create" in r for r in trusted.needs("publish", {"workflow_id": wid}))
    assert trusted.needs("schedule_create", {"workflow_id": wid, "name": "n", "cron": "0 9 * * *"})


def test_a_persons_publish_is_not_the_agents_approved_publish(trusted):
    wid = trusted.create()
    publish_by_person(trusted, wid)
    trusted.ok("save_draft", {"workflow_id": wid, "spec": REWORDED})
    assert any("first publish" in r for r in trusted.needs("publish", {"workflow_id": wid}))


def test_a_draft_a_person_changed_is_not_published_silently(trusted):
    wid = trusted.create()
    trusted.approved("publish", {"workflow_id": wid})
    with trusted.world.rest() as c:
        etag = c.get(f"/workflows/{wid}", headers=trusted.headers).headers["etag"]
        r = c.patch(f"/workflows/{wid}", json={"spec": REWORDED}, headers={**trusted.headers, "If-Match": etag})
    assert r.status_code == 200, r.text
    assert any("someone else" in r for r in trusted.needs("publish", {"workflow_id": wid}))


def test_another_agents_workflow_is_not_this_agents(world, secrets_key, cleanup):  # noqa: F811
    first = make_bot(world, secrets_key, {"change_approval": "first_publish"})
    wid = first.create()
    first.approved("publish", {"workflow_id": wid})
    spec = {"name": "Second", "instructions": "x", "model": {"provider": "test", "name": "echo"},
            "tools": ["workflows.manage"], "supervision": {"change_approval": "first_publish"}}
    other_agent = world.publish_agent(first.headers, spec)
    second = dataclasses.replace(first, agent_id=other_agent)
    second.run_id = second.new_run()
    second.ok("save_draft", {"workflow_id": wid, "spec": REWORDED, "confirm": True})
    assert any("did not create" in r for r in second.needs("publish", {"workflow_id": wid}))


def test_a_draft_test_run_asks_for_every_change(trusted):
    wid = trusted.create()
    trusted.approved("publish", {"workflow_id": wid})
    trusted.ok("save_draft", {"workflow_id": wid, "spec": REWORDED})
    draft = trusted.world.sql("SELECT spec FROM agent_versions WHERE agent_id = :a", a=trusted.agent_id)[0][0]
    run_id = uuid.uuid4()
    RunStore(trusted.world.app.state.database_engine).create_run(
        trusted.tenant, trusted.agent_id, None, "hi", run_id, options=RunOptions(draft_spec=draft), actor=ALICE)  # type: ignore[arg-type]
    found = trusted.ok("publish/assess", {"workflow_id": wid}, call="d1", run_id=str(run_id))
    assert found["needs_approval"] is True


# ------------------------------------------------------------------------------------------- schedules and runs

SCHEDULE = {"name": "daily", "cron": "0 9 * * *"}


def test_activating_asks_and_pausing_and_deleting_do_not(bot):
    wid = bot.create()
    bot.approved("publish", {"workflow_id": wid})
    args = {"workflow_id": wid, **SCHEDULE}
    assert bot.refused("schedule_create", args, call=uuid.uuid4().hex) == (409, "approval_required")
    sid = bot.approved("schedule_create", args)["id"]
    assert bot.ok("schedule_pause", {"schedule_id": sid})["active"] is False
    assert bot.refused("schedule_resume", {"schedule_id": sid}, call=uuid.uuid4().hex) == (409, "approval_required")
    assert bot.approved("schedule_resume", {"schedule_id": sid})["active"] is True
    assert [s["id"] for s in bot.ok("schedule_list", {"workflow_id": wid})["items"]] == [sid]
    assert bot.ok("schedule_delete", {"schedule_id": sid})["status"] == "deleted"
    actions = [a for a, outcome, _ in bot.audit() if outcome == "success"]
    for name in ("schedule_create", "schedule_pause", "schedule_resume", "schedule_delete"):
        assert f"agent_workflow.{name}" in actions


def test_first_publish_activates_an_approved_workflow_without_asking(trusted):
    wid = trusted.create()
    args = {"workflow_id": wid, **SCHEDULE}
    trusted.approved("publish", {"workflow_id": wid})
    assert trusted.needs("schedule_create", args) == []
    sid = trusted.ok("schedule_create", args, call=uuid.uuid4().hex)["id"]
    trusted.ok("schedule_pause", {"schedule_id": sid})
    assert trusted.ok("schedule_resume", {"schedule_id": sid}, call=uuid.uuid4().hex)["active"] is True


def test_a_schedule_input_that_names_a_secret_always_asks(trusted):
    spec = {**BASE, "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}}}
    wid = trusted.create(spec)
    trusted.approved("publish", {"workflow_id": wid})
    args = {"workflow_id": wid, **SCHEDULE, "input": {"key": "secret:alpha"}}
    assert trusted.needs("schedule_create", args) == ["passes a secret in its input: alpha"]
    assert trusted.needs("run_now", {"workflow_id": wid, "input": {"key": "secret:alpha"}})


def test_run_now_runs_a_published_workflow_as_the_runs_principal(bot):
    wid = bot.create()
    assert bot.refused("run_now", {"workflow_id": wid})[0] == 409  # nothing published
    bot.approved("publish", {"workflow_id": wid})
    started = bot.ok("run_now", {"workflow_id": wid}, call=uuid.uuid4().hex)
    row = bot.world.sql("SELECT principal, on_behalf_of, started_by_kind FROM runs WHERE id = :r", r=started["run_id"])[0]
    assert tuple(row) == ("user:alice", "alice", "user")


# ------------------------------------------------------------------------------------------- the run's principal


def use_openfga(world, roles: dict[str, set[str]]) -> None:  # noqa: F811
    engine = ModelServer().policy()
    engine.roles = {k: frozenset(v) for k, v in roles.items()}
    world.app.state.iam = dataclasses.replace(iam_of(world.app), policy=engine)


@pytest.mark.parametrize("roles,allowed", [({"viewer"}, False), ({"editor"}, True)])
def test_a_run_has_the_rights_of_its_person_and_no_more(bot, roles, allowed):
    use_openfga(bot.world, {"alice": roles})
    r = bot.post("save_draft", {"spec": BASE})
    assert (r.status_code == 200) is allowed, r.text
    if not allowed:
        assert r.status_code == 403
        assert ("agent_workflow.save_draft", "denied", None) in bot.audit()


def test_a_run_no_person_or_key_started_may_not_change_anything(bot):
    run_id = bot.new_run(RunActor(kind="service", subject="sched-1"))
    assert bot.ok("list", run_id=run_id)["workflows"] == []
    assert bot.refused("save_draft", {"spec": BASE}, run_id=run_id) == (403, "no_actor")
    legacy = bot.new_run(None)
    assert bot.refused("save_draft", {"spec": BASE}, run_id=legacy) == (403, "no_actor")


def test_a_child_run_acts_as_the_root_runs_starter(bot):
    root = bot.new_run(RunActor(kind="service", subject="sched-1"))
    child = uuid.uuid4()
    RunStore(bot.world.app.state.database_engine).create_child_agent_run(
        bot.tenant, bot.agent_id, 1, "hi", child, root, "s1")  # type: ignore[arg-type]
    assert bot.refused("save_draft", {"spec": BASE}, run_id=str(child)) == (403, "no_actor")


def key_run(bot: Bot, *scopes: str, **body: Any) -> tuple[str, str, str]:
    """(the key, its id, a run it started) of a new tenant key of the tenant, made by the admin alice."""
    key = bot.world.make_key(bot.headers, scopes=list(scopes), **body)
    key_id = key.split("_")[1]
    return key, key_id, bot.new_run(RunActor(kind="api_key", subject=key_id, key_id=key_id))


def test_a_key_that_started_the_run_keeps_its_scopes_and_allowlists(bot):
    wid = bot.create()
    other = bot.create(routine(name="Other"))
    allow = {"agent_ids": [bot.agent_id], "workflow_ids": [wid]}
    _, _, run_only = key_run(bot, "agui:run", **allow)
    assert bot.refused("list", run_id=run_only) == (403, "scope_required")
    assert bot.refused("save_draft", {"spec": BASE}, run_id=run_only) == (403, "scope_required")
    _, _, limited = key_run(bot, "manage", **allow)
    assert bot.ok("get", {"workflow_id": wid}, run_id=limited)["id"] == wid
    assert [w["id"] for w in bot.ok("list", run_id=limited)["workflows"]] == [wid]
    assert bot.refused("get", {"workflow_id": other}, run_id=limited)[0] == 404
    assert bot.refused("save_draft", {"spec": BASE}, run_id=limited)[0] == 403  # a restricted key creates nothing


def test_a_run_of_a_key_that_is_gone_or_revoked_has_no_access(bot):
    gone = bot.new_run(RunActor(kind="api_key", subject="gone", key_id="gone"))
    assert bot.refused("list", run_id=gone)[0] == 401
    _, key_id, run_id = key_run(bot, "manage")
    assert bot.ok("list", run_id=run_id)["workflows"] == []
    with bot.world.rest() as c:
        assert c.delete(f"/api-keys/{key_id}", headers=bot.headers).status_code == 204
    assert bot.refused("list", run_id=run_id)[0] == 401


def test_a_personal_keys_run_is_narrowed_to_the_key(bot):
    made = ApiKeyStore(bot.world.app.state.database_engine).create(
        bot.tenant, name="mine", scopes=["mcp"], created_by="alice", owner_subject="alice",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    run_id = bot.new_run(dataclasses.replace(ALICE, key_id=made.record.id))
    assert bot.ok("list", run_id=run_id)["workflows"] == []  # alice may change things; this key of hers may not
    assert bot.refused("save_draft", {"spec": BASE}, run_id=run_id) == (403, "scope_required")


def test_a_child_of_a_keys_run_is_the_keys_too(bot):
    _, key_id, root = key_run(bot, "mcp")
    child = uuid.uuid4()
    RunStore(bot.world.app.state.database_engine).create_child_agent_run(
        bot.tenant, bot.agent_id, 1, "hi", child, root, "s1")  # type: ignore[arg-type]
    assert bot.refused("save_draft", {"spec": BASE}, run_id=str(child)) == (403, "scope_required")


def test_a_key_run_never_borrows_the_roles_of_the_keys_creator(world, secrets_key, cleanup):  # noqa: F811
    use_openfga(world, {"alice": {"admin"}})
    bot = make_bot(world, secrets_key)
    _, _, managing = key_run(bot, "mcp", "manage")  # alice, an admin, made it; it has no `publish` scope
    wid = bot.ok("save_draft", {"spec": BASE}, run_id=managing)["id"]
    args = {"workflow_id": wid}
    assert bot.refused("publish/assess", args, call="c1", run_id=managing)[0] == 403
    assert bot.refused("publish", args, call="c1", run_id=managing)[0] == 403

    _, key_id, publishing = key_run(bot, "mcp", "manage", "publish")
    version = bot.approved("publish", args, run_id=publishing)
    assert version["version"] == 1
    assert bot.world.sql("SELECT created_by FROM workflow_versions WHERE workflow_id = :w", w=wid)[0][0] == f"apikey:{key_id}"
    started = bot.ok("run_now", args, call=uuid.uuid4().hex, run_id=publishing)
    row = bot.world.sql("SELECT started_by_key, principal FROM runs WHERE id = :r", r=started["run_id"])[0]
    assert tuple(row) == (key_id, f"api_key:{key_id}")  # what it starts stays the key's


# ------------------------------------------------------------------------------------------- who may answer a card

INTERRUPTS = ("publish", "schedule_create", "schedule_resume")


def interrupt(bot: Bot, action: str, run_id: str) -> tuple[dict[str, Any], str]:
    """A workflow ready for `action`, and the card the run `run_id` waits on for it: (the arguments, the call id)."""
    wid = bot.create(routine(name=f"R{uuid.uuid4().hex[:6]}"))
    args: dict[str, Any] = {"workflow_id": wid}
    if action != "publish":
        bot.approved("publish", args)
        schedule = {**args, **SCHEDULE}
        if action == "schedule_create":
            args = schedule
        else:
            sid = bot.approved("schedule_create", schedule)["id"]
            bot.ok("schedule_pause", {"schedule_id": sid})
            args = {"schedule_id": sid}
    call = uuid.uuid4().hex
    assert bot.ok(f"{action}/assess", args, call=call, run_id=run_id)["needs_approval"]
    bot.card(action, args, call, run_id)
    return args, call


def mcp_approve(bot: Bot, key: str, run_id: str, call: str):
    return bot.world.call(key, "approvals.decide", {"run_id": run_id, "kind": "tool", "key": call, "decision": "approve"})


def undecided(bot: Bot, run_id: str, call: str) -> bool:
    return bot.world.sql(
        "SELECT decided_at FROM pending_approvals WHERE run_id = :r AND approval_key = :k", r=run_id, k=call)[0][0] is None


@pytest.mark.parametrize("action", INTERRUPTS)
def test_a_key_without_the_approval_scope_cannot_answer_an_interrupt(bot, action):
    key, _, own_run = key_run(bot, "mcp", "manage", "publish")  # everything but approvals:own, on its own run
    for run_id in (own_run, bot.run_id):
        args, call = interrupt(bot, action, run_id)
        reply = mcp_approve(bot, key, run_id, call)
        assert reply.is_error and reply.error["code"] == "approval_needs_person", reply.data
        assert bot.decide(call, run_id=run_id, headers={"Authorization": f"Bearer {key}"}).status_code == 401
        assert bot.decide(call, run_id=run_id, headers={"Authorization": f"Bearer {bot.token(run_id)}"}).status_code == 401
        assert undecided(bot, run_id, call)
        assert bot.refused(action, args, call=call, run_id=run_id) == (409, "approval_required")


@pytest.mark.parametrize("action", INTERRUPTS)
def test_a_key_with_the_approval_scope_answers_only_the_runs_it_started(bot, action):
    scopes = ("mcp", "manage", "publish", "approvals:own")
    key, _, own_run = key_run(bot, *scopes)
    other, _, other_run = key_run(bot, *scopes)
    for run_id, stranger in ((bot.run_id, key), (other_run, key), (own_run, other)):
        args, call = interrupt(bot, action, run_id)
        reply = mcp_approve(bot, stranger, run_id, call)
        assert reply.is_error and reply.error["code"] == "approval_needs_person", reply.data
        assert undecided(bot, run_id, call)
    reply = mcp_approve(bot, key, own_run, call)  # the last card is the one of the key's own run
    assert not reply.is_error, reply.data
    assert bot.ok(action, args, call=call, run_id=own_run)


@pytest.mark.parametrize("action", INTERRUPTS)
def test_approving_a_card_needs_the_right_on_what_it_changes(world, secrets_key, cleanup, action):  # noqa: F811
    use_openfga(world, {"alice": {"admin"}, "vic": {"viewer"}})
    bot = make_bot(world, secrets_key)
    asyncio.run(world.app.state.iam.policy.grant(
        Grant("vic", "approver", ResourceRef("agent", bot.agent_id, bot.tenant))))
    args, call = interrupt(bot, action, bot.run_id)
    # vic may approve this agent's runs, but may not publish or run the workflow the card is about
    vic = {"Authorization": f"Bearer dev:{bot.tenant}:vic"}
    refused = bot.decide(call, headers=vic)
    assert refused.status_code in (403, 404), refused.text
    assert undecided(bot, bot.run_id, call)
    assert bot.decide(call).status_code == 200
    assert bot.ok(action, args, call=call)


def test_an_eval_run_changes_nothing(bot):
    root = bot.new_run()
    child = uuid.uuid4()
    RunStore(bot.world.app.state.database_engine).create_child_agent_run(
        bot.tenant, bot.agent_id, 1, "hi", child, root, "case-1")  # type: ignore[arg-type]
    bot.world.sql(
        "UPDATE runs SET kind = 'eval', eval_suite_id = :s, eval_suite_hash = 'h' WHERE id = :r",
        s=str(uuid.uuid4()), r=root)
    assert bot.refused("save_draft", {"spec": BASE}, run_id=str(child)) == (403, "eval_run")


# ------------------------------------------------------------------------------------------- the approval card


def test_the_card_lists_what_an_approval_would_grant(world, secrets_key, cleanup):  # noqa: F811
    use_openfga(world, {"alice": {"admin"}})
    bot = make_bot(world, secrets_key)
    with bot.world.rest() as c:
        stored = c.put("/secrets/alpha", json={"value": "fake-value"}, headers=bot.headers)
        assert stored.status_code == 200, stored.text
    spec = routine(step("call", "http.request", method="GET", url="https://api.example.com/a",
                        headers={"X-Key": "secret:alpha"}))
    wid = bot.create(spec)
    call = uuid.uuid4().hex
    found = bot.ok("publish/assess", {"workflow_id": wid}, call=call)
    assert "uses a new secret: alpha" in found["reasons"] and "alpha" in found["summary"]
    bot.card("publish", {"workflow_id": wid}, call)
    with bot.world.rest() as c:
        item = c.get(f"/approvals/{bot.run_id}/tool/{call}", headers=bot.headers).json()
    assert item.get("grants", {}).get("newly_uses", {}).get("secrets") == ["alpha"], (item, found)
    assert bot.decide(call).status_code == 200
    assert bot.ok("publish", {"workflow_id": wid}, call=call)["version"] == 1
