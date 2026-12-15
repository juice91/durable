"""The two changes the Architect of a connected chat product may make through the control tools: start a published workflow,
and create or change a schedule (below, "schedules"), each once a person approved the card (docs/mcp-control.md, "Connect an OAuth client").

The Architect's run acts with the connection's backing key (`architect` and `mcp`, no `manage`); the worker calls the
control endpoint with a run token, which these tests mint. The card itself is the worker's (worker_tests/
test_architect_connection_run.py). No worker here: a waiting approval is written through the event log, as the worker's
steps do."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from eap_iam import Decision, ResourceRef
from mcp.shared.exceptions import MCPError

from eap_api.deps import iam_of
from eap_run_store import ApiKeyStore, RunActor, RunStore
from eap_run_store.run_tokens import mint_run_token, signing_key

from .iam_model_engine import ModelServer
from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_mcp_oauth_flow import connect, oauth_world  # noqa: F401 - fixture

pytestmark = requires_pg

STUDIO = "https://studio.example.test"
START = "workflow.run.start"
SCHEDULE = "workflow.schedule.set"


class Members:
    """The membership source of the app: who holds which tenant role right now."""

    configured = True

    def __init__(self, roles: dict[str, set[str]]) -> None:
        self.roles = roles

    async def roles_of(self, tenant_id: str, subject: str) -> set[str]:
        return self.roles.get(subject, set())


@pytest.fixture
def setup(oauth_world, secrets_key, monkeypatch):  # noqa: F811
    """An editor's connection, a published workflow and a second one, and the Architect run `agent.chat` started for the
    connection; `token` is what the worker presents for that run."""
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO)
    w = oauth_world
    tokens, grant_id = connect(w)
    access = tokens["access_token"]
    key_id = w.store.get_grant(w.tenant, grant_id).backing_key_id
    workflow_id = w.world.publish_workflow(w.person, w.architect_id)
    other_workflow = w.world.publish_workflow(w.person, w.architect_id)
    turn = w.world.call(access, "agent.chat", {"agent_id": w.architect_id, "message": "run it", "wait_seconds": 0})
    assert not turn.is_error, turn.data
    members = Members({"zitadel:ada": {"editor"}})
    w.world.app.state.iam = dataclasses.replace(iam_of(w.world.app), membership=members)

    def token(run_id: str) -> str:
        return mint_run_token(signing_key(secrets_key), w.tenant, run_id)

    yield SimpleNamespace(
        w=w, world=w.world, tenant=w.tenant, access=access, grant_id=grant_id, key_id=key_id, members=members,
        workflow_id=workflow_id, other_workflow=other_workflow, run_id=turn.data["run_id"], token=token,
        architect_run=token(turn.data["run_id"]))
    w.world.sql("DELETE FROM workflow_versions WHERE tenant_id = :t", t=w.tenant)


def start(setup, bearer: str, workflow_id: str | None = None):
    return setup.world.call(bearer, START, {"workflow_id": workflow_id or setup.workflow_id, "input": {"q": "go"}})


def run_of_key(setup, key_id: str) -> str:
    """A live Architect run started by `key_id`, as `agent.chat` records one; its token."""
    run_id = uuid.uuid4()
    RunStore(setup.world.app.state.database_engine).create_run(
        setup.tenant, uuid.UUID(setup.w.architect_id), 1, "hi", run_id,
        actor=RunActor(kind="api_key", subject=key_id, key_id=key_id))
    return setup.token(str(run_id))


def new_key_id(setup, scopes: list[str]) -> str:
    made = ApiKeyStore(setup.world.app.state.database_engine).create(
        setup.tenant, name="k", created_by="test", scopes=scopes)
    return made.record.id


def workflow_runs_of(setup) -> list[tuple]:
    return setup.world.sql(
        "SELECT id, principal, started_by_key, on_behalf_of FROM runs WHERE tenant_id = :t AND kind = 'workflow'",
        t=setup.tenant)


def openfga(setup) -> None:
    """The real role model for the workflows published from here on: `ada` is an editor."""
    server = ModelServer()
    engine = server.policy()
    engine.roles = {"zitadel:ada": frozenset({"editor"})}
    setup.world.app.state.iam = dataclasses.replace(iam_of(setup.world.app), policy=engine)
    for workflow_id in (setup.workflow_id, setup.other_workflow):
        asyncio.run(engine.register_resource(ResourceRef("workflow", workflow_id, setup.tenant), None))


@pytest.mark.parametrize("policy", ["openaccess", "openfga"])
def test_the_architect_run_of_a_connection_starts_a_published_workflow(setup, policy):
    if policy == "openfga":
        openfga(setup)
    started = start(setup, setup.architect_run)
    assert not started.is_error, started.data
    ((run_id, principal, started_by_key, on_behalf_of),) = workflow_runs_of(setup)
    assert str(run_id) == str(started.data["run_id"])
    # As a run a person starts from the Architect: its Architect run is the actor. The key is what bounds its rights.
    assert (principal, started_by_key, on_behalf_of) == (f"run:architect-run:{setup.run_id}", setup.key_id, None)
    # Item 4: the connection and the Architect's run both follow it.
    for bearer in (setup.access, setup.architect_run):
        waited = setup.world.call(bearer, "workflow.run.wait", {"run_id": str(run_id), "timeout_seconds": 0})
        assert not waited.is_error, waited.data
        report = setup.world.call(bearer, "workflow.run.result", {"run_id": str(run_id)})
        assert not report.is_error and "go" in report.data["input"], report.data


def test_the_connection_itself_cannot_start_a_workflow(setup):
    refused = start(setup, setup.access)
    assert refused.error["code"] == "scope_required", refused.data
    assert workflow_runs_of(setup) == []


@pytest.mark.parametrize("scopes", [["mcp"], ["mcp", "architect"]], ids=["mcp_only", "architect_key_without_a_grant"])
def test_a_run_of_any_other_key_without_manage_is_refused(setup, scopes):
    refused = start(setup, run_of_key(setup, new_key_id(setup, scopes)))
    assert refused.error["code"] in ("scope_required", "forbidden"), refused.data
    assert workflow_runs_of(setup) == []


@pytest.mark.parametrize("roles", [{"viewer"}, set()], ids=["viewer", "removed"])
def test_the_person_behind_the_connection_must_still_be_allowed(setup, roles):
    setup.members.roles["zitadel:ada"] = roles
    refused = start(setup, setup.architect_run)
    assert refused.error["code"] == "forbidden", refused.data
    assert workflow_runs_of(setup) == []


def test_the_policy_engine_is_asked_about_the_person(setup, monkeypatch):
    openfga(setup)
    policy = setup.world.app.state.iam.policy
    check = policy.check

    async def not_this_person(principal, action, resource):
        if principal.kind == "user":  # the person, not the key the run acts with
            return Decision(allowed=False, reason="deny:no_grant")
        return await check(principal, action, resource)

    monkeypatch.setattr(policy, "check", not_this_person)
    refused = start(setup, setup.architect_run)
    assert refused.is_error and refused.error["code"] in ("forbidden", "not_found"), refused.data
    assert workflow_runs_of(setup) == []


@pytest.mark.parametrize("ended", ["client_disabled", "scope_narrowed"])
def test_a_connection_that_may_no_longer_change_anything_starts_nothing(setup, ended):
    if ended == "client_disabled":
        setup.world.sql("UPDATE mcp_oauth_clients SET enabled = false WHERE id = :c", c=setup.w.client.id)
    else:
        setup.world.sql("UPDATE mcp_oauth_clients SET allowed_scopes = '[\"mcp\"]' WHERE id = :c", c=setup.w.client.id)
    refused = start(setup, setup.architect_run)
    assert refused.error["code"] == "forbidden", refused.data
    assert workflow_runs_of(setup) == []


def test_a_workflow_outside_the_keys_allowlist_is_refused(setup):
    setup.world.sql(
        "UPDATE api_keys SET workflow_ids = CAST(:w AS jsonb) WHERE id = :k",
        w=f'["{setup.workflow_id}"]', k=setup.key_id)
    refused = start(setup, setup.architect_run, setup.other_workflow)
    assert refused.error["code"] == "not_found", refused.data
    assert workflow_runs_of(setup) == []
    assert not start(setup, setup.architect_run).is_error


# ------------------------------------------------------------------------- nothing else: what is listed and refused


def listed(setup, bearer: str) -> dict[str, set[str]]:
    async def go():
        async with setup.world.session(bearer) as client:
            return {t.name: set((t.meta or {}).get("fastmcp", {}).get("tags", ())) for t in await client.list_tools()}

    return asyncio.run(go())


def test_the_run_is_offered_the_reads_and_the_two_changes(setup):
    everything = listed(setup, setup.world.make_key(setup.w.person, scopes=["mcp", "manage"]))
    changes = {name for name, tags in everything.items() if "manage" in tags}
    seen = listed(setup, setup.architect_run)
    assert set(seen) == (set(everything) - changes) | {START, SCHEDULE}
    mcp_only = run_of_key(setup, new_key_id(setup, ["mcp"]))
    assert set(listed(setup, mcp_only)) == set(everything) - changes


def test_every_other_change_is_refused_to_that_run(setup):
    everything = listed(setup, setup.world.make_key(setup.w.person, scopes=["mcp", "manage"]))
    others = sorted(n for n, tags in everything.items() if "manage" in tags and n not in (START, SCHEDULE) and "human_only" not in tags)
    assert len(others) > 20

    async def call_all():
        async with setup.world.session(setup.architect_run) as client:
            return {name: await client.call_tool(name, {}, raise_on_error=False) for name in others}

    for name, result in asyncio.run(call_all()).items():
        assert result.is_error, name
    # The guard answers before the arguments are read for any call it gets (empty arguments fail validation first).
    refused = setup.world.call(setup.architect_run, "workflow.publish", {"workflow_id": setup.workflow_id})
    assert refused.error["code"] == "scope_required", refused.data


def test_a_person_runs_listing_is_unchanged(setup):
    everything = listed(setup, setup.world.make_key(setup.w.person, scopes=["mcp", "manage"]))
    run_id = uuid.uuid4()
    RunStore(setup.world.app.state.database_engine).create_run(
        setup.tenant, uuid.UUID(setup.w.architect_id), 1, "hi", run_id,
        actor=RunActor(kind="user", subject="zitadel:ada", on_behalf_of="zitadel:ada", roles=("editor",)))
    assert listed(setup, setup.token(str(run_id))) == everything


# ------------------------------------------------------------------------- cards inside the started run


def waiting(setup, run_id, kind: str, key: str) -> None:
    run_store, event_log = setup.world.app.state.run_stores
    run_store.mark_running(setup.tenant, uuid.UUID(str(run_id)))
    data = {"deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), "workflow_id": str(run_id)}
    if kind == "tool":
        data |= {"tool_call_id": key, "tool_name": "send_email", "args": {}}
    else:
        data |= {"step_id": key, "prompt": "OK?", "timeout_hours": 1}
    event_log.append_approval_waiting(setup.tenant, uuid.UUID(str(run_id)), kind, key, data)


def decide(setup, bearer: str, run_id, kind: str, key: str):
    return setup.world.call(bearer, "approvals.decide", {
        "run_id": str(run_id), "kind": kind, "key": key, "decision": "approve"})


@pytest.mark.parametrize("card", ["step", "agent_step_tool"])
def test_a_card_inside_the_started_workflow_is_a_persons_in_studio(setup, card):
    started = start(setup, setup.architect_run)
    assert not started.is_error, started.data
    run_id, kind, key = str(started.data["run_id"]), "step", "check_gate"
    if card == "agent_step_tool":  # the card of the agent run a step of the workflow runs
        runs = RunStore(setup.world.app.state.database_engine)
        runs.mark_running(setup.tenant, uuid.UUID(run_id))
        child = uuid.uuid4()
        runs.create_child_agent_run(setup.tenant, uuid.UUID(setup.w.architect_id), 1, "hi", child, uuid.UUID(run_id), "ask")
        run_id, kind, key = str(child), "tool", "call_9"
    waiting(setup, run_id, kind, key)
    refused = decide(setup, setup.access, run_id, kind, key)
    assert refused.error["code"] == "approval_needs_person", refused.data
    assert refused.error["message"].endswith(f"Open it in Studio: {STUDIO}/approvals?approval={run_id}%3A{key}")
    with setup.world.rest() as c:
        path = f"/runs/{run_id}/tool-approvals/{key}" if kind == "tool" else f"/workflows/runs/{run_id}/steps/{key}"
        done = c.post(f"{path}/approve", json={}, headers=setup.w.person)
    assert done.status_code == 200, done.text


def test_the_connection_still_decides_the_cards_of_its_architect_run_and_its_sub_agents(setup):
    waiting(setup, setup.run_id, "tool", "call_1")
    runs = RunStore(setup.world.app.state.database_engine)
    child = uuid.uuid4()
    runs.mark_running(setup.tenant, uuid.UUID(setup.run_id))
    runs.create_child_agent_run(
        setup.tenant, uuid.UUID(setup.w.architect_id), 1, "hi", child, uuid.UUID(setup.run_id), "helper")
    waiting(setup, child, "tool", "call_2")
    for run_id, key in ((child, "call_2"), (setup.run_id, "call_1")):
        done = decide(setup, setup.access, run_id, "tool", key)
        assert not done.is_error, done.data


def test_an_approvals_own_key_keeps_deciding_the_runs_of_workflows_it_started(setup):
    key = setup.world.make_key(setup.w.person, scopes=["mcp", "manage", "approvals:own"])
    started = start(setup, key)
    assert not started.is_error, started.data
    waiting(setup, started.data["run_id"], "step", "check_gate")
    done = decide(setup, key, started.data["run_id"], "step", "check_gate")
    assert not done.is_error, done.data


# ------------------------------------------------------------------------------- schedules


def set_schedule(setup, bearer: str, workflow_id: str | None = None, **args):
    return setup.world.call(bearer, SCHEDULE, {"workflow_id": workflow_id or setup.workflow_id, **args})


def new_schedule(setup, headers=None, workflow_id: str | None = None, **body) -> dict:
    """A schedule a person made in Studio: cron daily at 09:00 Taipei, input `{"q": "old"}`."""
    spec = {"name": "daily", "cron": "0 9 * * *", "timezone": "Asia/Taipei", "input": {"q": "old"}, **body}
    with setup.world.rest() as c:
        made = c.post(f"/workflows/{workflow_id or setup.workflow_id}/schedules", json=spec,
                      headers=headers or setup.w.person)
    assert made.status_code == 201, made.text
    return made.json()


def schedules_of(setup, tenant: str | None = None) -> list[tuple]:
    return [tuple(r) for r in setup.world.sql(
        "SELECT name, cron, timezone, input, active FROM workflow_schedules WHERE tenant_id = :t ORDER BY name",
        t=tenant or setup.tenant)]


OLD = ("daily", "0 9 * * *", "Asia/Taipei", {"q": "old"}, True)


@pytest.mark.parametrize("policy", ["openaccess", "openfga"])
def test_the_architect_run_of_a_connection_changes_and_creates_schedules(setup, policy):
    if policy == "openfga":
        openfga(setup)  # before the schedule, so that it is registered as any other
    sid = new_schedule(setup)["id"]

    def change(**args) -> tuple:
        done = set_schedule(setup, setup.architect_run, schedule_id=sid, **args)
        assert not done.is_error, done.data
        ((name, cron, zone, value, active),) = schedules_of(setup)
        return name, cron, zone, value, active

    # Each call changes what it names and nothing else.
    assert change(input={"q": "new"}) == ("daily", "0 9 * * *", "Asia/Taipei", {"q": "new"}, True)
    assert change(cron="30 7 * * *") == ("daily", "30 7 * * *", "Asia/Taipei", {"q": "new"}, True)
    assert change(timezone="UTC") == ("daily", "30 7 * * *", "UTC", {"q": "new"}, True)
    assert change(active=False) == ("daily", "30 7 * * *", "UTC", {"q": "new"}, False)

    made = set_schedule(setup, setup.architect_run, name="weekly", cron="0 8 * * 1", input={"q": "hi"})
    assert not made.is_error, made.data
    assert ("weekly", "0 8 * * 1", "UTC", {"q": "hi"}, True) in schedules_of(setup)


def test_the_connection_itself_cannot_set_a_schedule(setup):
    sid = new_schedule(setup)["id"]
    for args in ({"schedule_id": sid, "cron": "0 1 * * *"}, {"name": "n", "cron": "0 1 * * *", "input": {"q": "x"}}):
        refused = set_schedule(setup, setup.access, **args)
        assert refused.error["code"] == "scope_required", refused.data
    assert schedules_of(setup) == [OLD]


def refused_both_ways(setup, sid: str, code: str, workflow_id: str | None = None) -> None:
    for args in ({"schedule_id": sid, "cron": "0 1 * * *"}, {"name": "n", "cron": "0 1 * * *", "input": {"q": "x"}}):
        refused = set_schedule(setup, setup.architect_run, workflow_id, **args)
        assert refused.is_error and refused.error["code"] == code, refused.data


@pytest.mark.parametrize("roles", [{"viewer"}, set()], ids=["viewer", "removed"])
def test_a_person_who_may_no_longer_start_may_not_schedule(setup, roles):
    sid = new_schedule(setup)["id"]
    setup.members.roles["zitadel:ada"] = roles
    refused_both_ways(setup, sid, "forbidden")
    assert schedules_of(setup) == [OLD]


@pytest.mark.parametrize("ended", ["revoked", "client_disabled", "scope_narrowed"])
def test_a_connection_that_ended_changes_no_schedule(setup, ended):
    sid = new_schedule(setup)["id"]
    if ended == "revoked":  # the backing key goes with the grant: refused before any tool is reached
        assert setup.w.store.revoke_grant(setup.tenant, setup.grant_id, "ada", None, datetime.now(timezone.utc))
        with pytest.raises(MCPError):
            set_schedule(setup, setup.architect_run, schedule_id=sid, cron="0 1 * * *")
        assert schedules_of(setup) == [OLD]
        return
    elif ended == "client_disabled":
        setup.world.sql("UPDATE mcp_oauth_clients SET enabled = false WHERE id = :c", c=setup.w.client.id)
    else:
        setup.world.sql("UPDATE mcp_oauth_clients SET allowed_scopes = '[\"mcp\"]' WHERE id = :c", c=setup.w.client.id)
    refused_both_ways(setup, sid, "forbidden")
    assert schedules_of(setup) == [OLD]


def test_a_schedule_of_a_workflow_outside_the_keys_allowlist_is_refused(setup):
    sid = new_schedule(setup, workflow_id=setup.other_workflow)["id"]
    setup.world.sql(
        "UPDATE api_keys SET workflow_ids = CAST(:w AS jsonb) WHERE id = :k",
        w=f'["{setup.workflow_id}"]', k=setup.key_id)
    refused_both_ways(setup, sid, "not_found", setup.other_workflow)
    # Naming the allowed workflow does not reach the other one's schedule.
    refused = set_schedule(setup, setup.architect_run, schedule_id=sid, cron="0 1 * * *")
    assert refused.error["code"] == "not_found", refused.data
    assert schedules_of(setup) == [OLD]


def test_a_schedule_of_another_workflow_or_tenant_is_not_found(setup):
    other = new_schedule(setup, workflow_id=setup.other_workflow)["id"]
    elsewhere, _ = setup.world.tenant_of("mallory")
    theirs = {"Authorization": f"Bearer person:{elsewhere}:mo"}
    helper = setup.world.publish_agent(theirs)
    foreign = new_schedule(setup, headers=theirs, workflow_id=setup.world.publish_workflow(theirs, helper))["id"]
    for sid in (other, foreign):
        refused = set_schedule(setup, setup.architect_run, schedule_id=sid, cron="0 1 * * *")
        assert refused.error["code"] == "not_found", refused.data
    assert schedules_of(setup) == schedules_of(setup, elsewhere) == [OLD]
    setup.world.sql("DELETE FROM workflow_versions WHERE tenant_id = :t", t=elsewhere)


def test_a_manage_key_and_a_person_change_the_timezone_to_utc(setup):
    """`UTC` used to read as "not given"."""
    key = setup.world.make_key(setup.w.person, scopes=["mcp", "manage"])
    sid = new_schedule(setup)["id"]
    done = set_schedule(setup, key, schedule_id=sid, timezone="UTC")
    assert not done.is_error and done.data["timezone"] == "UTC", done.data
    # Left out, it stays; a create without one is UTC.
    assert set_schedule(setup, key, schedule_id=sid, cron="0 2 * * *").data["timezone"] == "UTC"
    made = set_schedule(setup, key, name="n", cron="0 1 * * *", input={"q": "x"})
    assert made.data["timezone"] == "UTC", made.data
