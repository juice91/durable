"""What an API key may do, who may decide an approval, and whose rights a key-started run acts with (docs/iam.md,
"API keys" and "Approvals"). The real `OpenFgaPolicy` over `ModelServer` (admin ann, editor eve, viewer vic), the real
API on Postgres, and a scripted DBOS client that plays the worker: a turn stops at a gated tool call and completes once
the decision wakes it."""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam import Grant, ResourceRef
from eap_run_store import ApiKeyStore, EventLog, RunStore
from eap_run_store.run_tokens import mint_run_token, signing_key
from eap_secrets import KEY_ENV, generate_key
from fastapi.testclient import TestClient
from sqlalchemy import text

from eap_api.app import create_app
from eap_api.deps import iam_of
from eap_api.launcher import DBOSRunLauncher, LauncherSettings, get_run_launcher
from eap_api.routes.ag_ui import AgUiRouteSettings, get_agui_settings
from eap_api.sse import StreamSettings, get_delta_source, get_stream_settings, no_deltas

from .conftest import get_auth_header
from .iam_model_engine import ModelServer
from .run_helpers import PG_URL, cleanup_tenant, hard_timeout, iter_frames, requires_pg
from .test_workflow_runs_api import AGENT_SPEC

pytestmark = requires_pg

API = "/api/v1"
ROLES = {"ann": {"admin"}, "eve": {"editor"}, "vic": {"viewer"}}
GATED = "tickets.create"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(KEY_ENV, generate_key())
    with hard_timeout(90):
        yield


class Members:
    configured = True

    async def roles_of(self, tenant_id: str, subject: str) -> frozenset[str]:
        return frozenset(ROLES.get(subject, ()))


class Worker:
    """Plays the worker: a turn whose input is JSON `{tool, args}` waits for approval of that call; the wake-up of the
    decision completes it."""

    def __init__(self) -> None:
        self.app: Any = None
        self.runs: dict[str, str] = {}  # run id -> tenant
        self.notified: list[str] = []

    def enqueue(self, options: dict[str, Any], *args: Any) -> None:
        run_id, tenant_id = args[0], args[1]
        input_text = args[5]
        self.runs[run_id] = tenant_id
        try:
            call = json.loads(input_text)
        except ValueError:
            return
        log = EventLog(self.app.state.database_engine)
        rid = uuid.UUID(run_id)
        if log.get_event(tenant_id, rid, "start") is not None:
            return
        log.append(tenant_id, rid, "start", "run_started", {})
        log.append_approval_waiting(tenant_id, rid, "tool", "call_1", {
            "tool_call_id": "call_1", "tool_name": call["tool"], "args": call["args"], "batch": ["call_1"],
            "workflow_id": run_id, "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        })

    def send(self, destination_id: str, message: Any, topic: str | None = None, **_: Any) -> None:
        self.notified.append(destination_id)
        tenant_id = self.runs[destination_id]
        log = EventLog(self.app.state.database_engine)
        rid = uuid.UUID(destination_id)
        log.append(tenant_id, rid, "end", "run_completed", {"output": "done"})
        RunStore(self.app.state.database_engine).set_status(tenant_id, rid, "completed", output="done")


class World:
    def __init__(self, app: Any, client: TestClient, worker: Worker) -> None:
        self.app, self.client, self.worker = app, client, worker
        self.tenant = f"t{uuid.uuid4().hex[:10]}"
        self.server = ModelServer()
        self.engine = self.server.policy()
        self.engine.roles = {k: frozenset(v) for k, v in ROLES.items()}
        iam = iam_of(app)
        app.state.iam = dataclasses.replace(iam, policy=self.engine)
        for provider in app.state.iam.chain.providers:
            if getattr(provider, "name", None) == "apikey":
                provider._membership = Members()

    def h(self, user: str) -> dict[str, str]:
        return get_auth_header(self.tenant, user)

    def key(self, *scopes: str, owner: str | None = None, creator: str = "ann", **kw: Any) -> tuple[str, dict[str, str]]:
        """(key id, headers) of a new key; `owner` makes it a personal key."""
        made = ApiKeyStore(self.app.state.database_engine).create(
            self.tenant, name="k", scopes=list(scopes), created_by=owner or creator, owner_subject=owner,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1), **kw,
        )
        return made.record.id, {"Authorization": f"Bearer {made.key}"}

    def server_named(self, name: str = "tickets") -> None:
        r = self.client.post(f"{API}/mcp-servers", json={"name": name, "url": "https://example.com/mcp"}, headers=self.h("ann"))
        assert r.status_code in (200, 201), r.text

    def agent(self, *, user: str = "ann", server: str | None = None, publish: bool = True) -> str:
        spec = {**AGENT_SPEC, "name": f"A{uuid.uuid4().hex[:6]}"}
        if server:
            spec["mcp_tools"] = [{"server": server, "tool": "list"}]
        r = self.client.post(f"{API}/agents", json={"spec": spec}, headers=self.h(user))
        assert r.status_code == 201, r.text
        agent_id = r.json()["id"]
        if publish:
            done = self.client.post(f"{API}/agents/{agent_id}/versions", headers=self.h("ann"))
            assert done.status_code == 201, done.text
        return agent_id

    def grant(self, user: str, relation: str, kind: str, resource_id: str) -> None:
        import asyncio

        asyncio.run(self.engine.grant(Grant(user, relation, ResourceRef(kind, resource_id, self.tenant))))

    def agui(self, headers: dict[str, str], agent_id: str, thread: str, run: str, *, call: dict | None = None,
             resume: list | None = None) -> tuple[int, dict | None, list]:
        payload: dict[str, Any] = {
            "threadId": thread, "runId": run, "tools": [], "context": [], "state": None, "forwardedProps": {},
            "messages": [] if call is None else [{"id": f"m-{run}", "role": "user", "content": json.dumps(call)}],
        }
        if resume is not None:
            payload["resume"] = resume
        with self.client.stream("POST", f"{API}/ag-ui/agents/{agent_id}", json=payload, headers=headers) as r:
            if r.status_code != 200:
                r.read()
                return r.status_code, r.json(), []
            return 200, None, list(iter_frames(r, deadline_s=30))

    def waiting_turn(self, headers: dict[str, str], agent_id: str, thread: str, tool: str = GATED,
                     args: dict | None = None) -> list[dict[str, Any]]:
        """A turn that stops at a gated call; the resume entries approving it."""
        status, body, frames = self.agui(headers, agent_id, thread, "r1", call={"tool": tool, "args": args or {}})
        assert status == 200, body
        finished = next(f.data for f in reversed(frames) if f.data and f.data["type"] == "RUN_FINISHED")
        ids = [i["id"] for i in finished["outcome"]["interrupts"]]
        return [{"interruptId": i, "status": "resolved", "payload": {"approved": True}} for i in ids]

    def decisions(self) -> list[str]:
        with self.app.state.database_engine.connect() as conn:
            return [r[0] for r in conn.execute(text(
                "SELECT decided_by FROM pending_approvals WHERE tenant_id = :t AND decided_at IS NOT NULL"),
                {"t": self.tenant})]

    def granted(self) -> list[tuple[str, str, str]]:
        return [t for t in self.server.tuples if t[1] == "granted_to"]


@pytest.fixture
def world():
    worker = Worker()
    app = create_app(database_url=PG_URL)
    worker.app = app
    app.dependency_overrides[get_run_launcher] = lambda: DBOSRunLauncher(
        LauncherSettings("postgresql://unused/x", "dbos", "keys-test"), client=worker
    )
    app.dependency_overrides[get_stream_settings] = lambda: StreamSettings(poll_interval=0.02, heartbeat_interval=0.1)
    app.dependency_overrides[get_delta_source] = lambda: no_deltas
    app.dependency_overrides[get_agui_settings] = lambda: AgUiRouteSettings(previous_turn_wait_s=5.0)
    with TestClient(app) as client:
        w = World(app, client, worker)
        yield w
    engine = app.state.database_engine
    with engine.begin() as conn:
        delete_tenant_rows(conn, w.tenant, "api_keys", "pending_approvals")
    cleanup_tenant(engine, w.tenant)
    with engine.begin() as conn:
        delete_tenant_rows(conn, w.tenant, "tenant_secrets", "mcp_server_secrets", "mcp_servers")
    engine.dispose()


# --------------------------------------------------------------------------- approvals need a person


def test_a_tenant_agui_key_cannot_approve_an_interrupt(world: World):
    agent_id = world.agent()
    _, headers = world.key("agui:run")
    resume = world.waiting_turn(headers, agent_id, "thread-1")

    status, body, _ = world.agui(headers, agent_id, "thread-1", "r2", resume=resume)

    assert status == 403, body
    assert body["code"] == "approval_needs_person", body
    assert world.decisions() == [] and world.worker.notified == []


def test_a_key_with_the_approval_scope_decides_only_the_runs_it_started(world: World):
    agent_id = world.agent()
    key_id, headers = world.key("agui:run", "approvals:own")
    _, other = world.key("agui:run", "approvals:own")
    resume = world.waiting_turn(headers, agent_id, "thread-1")

    refused = world.agui(other, agent_id, "thread-1", "r2", resume=resume)
    assert refused[0] == 403 and refused[1]["code"] == "approval_needs_person", refused[1]
    assert world.decisions() == []

    status, body, _ = world.agui(headers, agent_id, "thread-1", "r3", resume=resume)
    assert status == 200, body
    assert world.decisions() == [f"apikey:{key_id}"]


def test_a_key_with_the_approval_scope_cannot_decide_a_persons_run(world: World):
    agent_id = world.agent()
    resume = world.waiting_turn(world.h("ann"), agent_id, "thread-1")
    _, headers = world.key("agui:run", "approvals:own")

    status, body, _ = world.agui(headers, agent_id, "thread-1", "r2", resume=resume)

    assert status == 403, body
    assert world.decisions() == []


def test_a_resume_of_an_already_decided_interrupt_needs_no_approval_right(world: World):
    agent_id = world.agent()
    _, headers = world.key("agui:run")
    resume = world.waiting_turn(headers, agent_id, "thread-1")
    run_id = next(iter(world.worker.runs))
    done = world.client.post(f"{API}/runs/{run_id}/tool-approvals/call_1/approve", headers=world.h("ann"))
    assert done.status_code == 200, done.text

    status, body, _ = world.agui(headers, agent_id, "thread-1", "r2", resume=resume)

    assert status == 200, body
    assert world.decisions() == ["ann"]


def test_an_editor_without_approve_cannot_answer_an_interrupt(world: World):
    agent_id = world.agent()
    resume = world.waiting_turn(world.h("eve"), agent_id, "thread-e")

    status, body, _ = world.agui(world.h("eve"), agent_id, "thread-e", "r2", resume=resume)

    assert status == 403, body
    assert world.decisions() == []


def test_a_resumes_decisions_leave_no_database_connection_held(world: World):
    """The caller of `decide_batch` (an AG-UI resume) streams for as long as the run takes: what the checks read must
    not keep a pooled connection meanwhile."""
    from eap_iam import Principal
    from eap_run_store import ApprovalStore
    from sqlalchemy.orm import Session

    from eap_api.services.access import Access
    from eap_api.services.approvals import ApprovalService, PendingDecision
    from eap_api.services.authz import AuthzService

    agent_id = world.agent()
    world.waiting_turn(world.h("ann"), agent_id, "thread-s", "architect__publish_agent", {"id": agent_id})
    run_id = next(iter(world.worker.runs))
    engine = world.app.state.database_engine
    runs, events = world.app.state.run_stores
    ann = Principal(tenant_id=world.tenant, kind="user", subject="ann", provider="t", roles=frozenset({"admin"}))
    launcher = DBOSRunLauncher(LauncherSettings("postgresql://unused/x", "dbos", "keys-test"), client=world.worker)
    with Session(engine) as session:
        service = ApprovalService(
            ApprovalStore(engine), events, launcher, Access(AuthzService(world.engine), ann), session, runs
        )
        (result,) = service.decide_batch(
            world.tenant, "ann", [PendingDecision(run_id, "tool", "call_1", "approved", None)]
        )
        assert result.outcome == "created"
        assert not session.in_transaction()


# --------------------------------------------------------------------------- publish cards


def _publish_card(world: World, headers: dict[str, str]) -> tuple[str, list[dict[str, Any]]]:
    """(agent id, resume) of a waiting card that publishes an agent newly using an MCP server."""
    world.server_named()
    host = world.agent()
    target = world.agent(user="eve", server="tickets", publish=False)
    resume = world.waiting_turn(headers, host, "thread-p", "architect__publish_agent", {"id": target})
    world.grant("eve", "approver", "agent", host)
    return host, resume


def test_a_non_admin_cannot_approve_a_publish_card_over_agui(world: World):
    host, resume = _publish_card(world, world.h("eve"))

    status, body, _ = world.agui(world.h("eve"), host, "thread-p", "r2", resume=resume)

    assert status == 403, body
    assert body["code"] == "grant_approval_required", body
    assert world.decisions() == [] and world.granted() == []


def test_an_admins_agui_approval_of_a_publish_card_writes_the_grant(world: World):
    host, resume = _publish_card(world, world.h("ann"))

    status, body, _ = world.agui(world.h("ann"), host, "thread-p", "r2", resume=resume)

    assert status == 200, body
    assert world.decisions() == ["ann"]
    assert len(world.granted()) == 1
    with world.app.state.database_engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT actor_subject, detail FROM audit_log WHERE tenant_id = :t AND action = 'grant_agent_use'"),
            {"t": world.tenant}).all()
    assert [(r[0], r[1]["reason"]) for r in rows] == [("ann", "approved publish")]


@pytest.mark.parametrize("tool,args", [
    ("architect__publish_agent", lambda t: {"id": t}),
    ("architect__archive_agent", lambda t: {"id": t}),
    ("control__agent_publish", lambda t: {"agent_id": t}),
    ("control__agent_archive", lambda t: {"agent_id": t}),
])
def test_approving_a_publish_or_archive_card_needs_that_right_on_the_target(world: World, tool, args):
    host = world.agent()
    target = world.agent()  # ann's: vic may neither publish nor archive it
    resume = world.waiting_turn(world.h("ann"), host, "thread-t", tool, args(target))
    run_id = next(iter(world.worker.runs))
    world.grant("vic", "approver", "agent", host)

    refused = world.client.post(f"{API}/runs/{run_id}/tool-approvals/call_1/approve", headers=world.h("vic"))
    assert refused.status_code == 403, refused.text
    assert world.agui(world.h("vic"), host, "thread-t", "r2", resume=resume)[0] in (403, 404)
    assert world.decisions() == []

    # Denying grants nothing: the approver may.
    denied = world.client.post(f"{API}/runs/{run_id}/tool-approvals/call_1/deny", headers=world.h("vic"))
    assert denied.status_code == 200, denied.text


# --------------------------------------------------------------------------- runs started by a key


def _architect_run(world: World, headers: dict[str, str]) -> str:
    """A live run of the built-in Architect started with `headers` over AG-UI."""
    agent_id = world.agent()
    with world.app.state.database_engine.begin() as conn:
        conn.execute(text("UPDATE agents SET builtin = true, slug = 'architect' WHERE id = :i"), {"i": agent_id})
    status, body, _ = world.agui(headers, agent_id, "thread-a", "r1", call={"tool": GATED, "args": {}})
    assert status == 200, body
    return next(iter(world.worker.runs))


def _run_principal(world: World, run_id: str, monkeypatch):
    import asyncio

    from eap_iam import RequestView

    secret = generate_key()
    monkeypatch.setenv(KEY_ENV, secret)
    token = mint_run_token(signing_key(secret), world.tenant, run_id)
    view = RequestView(headers={"authorization": f"Bearer {token}"}, accepts=frozenset({"run"}))
    return asyncio.run(world.app.state.iam.chain.authenticate(view))


def _allowed(world: World, principal, action: str, kind: str, resource_id: str | None = None) -> bool:
    import asyncio

    from eap_api.services.authz import AuthzService

    ref = ResourceRef(kind, resource_id, world.tenant)
    return asyncio.run(AuthzService(world.engine).check(principal, action, ref)).allowed


@pytest.mark.parametrize("owner", [None, "eve"])
def test_a_run_started_by_a_key_does_not_act_with_its_creators_roles(world: World, monkeypatch, owner):
    # The tenant key was made by the admin ann; the personal key is eve's (an editor).
    key_id, headers = world.key("agui:run", owner=owner, creator="ann")
    run_id = _architect_run(world, headers)

    principal = _run_principal(world, run_id, monkeypatch)

    assert principal.kind == "run"
    assert "admin" not in principal.roles
    assert _allowed(world, principal, "read", "tenant", world.tenant)
    for action, kind in (("create", "secret"), ("create", "agent"), ("create", "mcp_server"),
                         ("manage_connections", "tenant"), ("manage_members", "tenant")):
        assert not _allowed(world, principal, action, kind, world.tenant if kind == "tenant" else None), (action, kind)


def test_a_revoked_keys_run_loses_its_access(world: World, monkeypatch):
    from eap_iam import AuthError

    key_id, headers = world.key("agui:run")
    run_id = _architect_run(world, headers)
    ApiKeyStore(world.app.state.database_engine).revoke(world.tenant, key_id)

    with pytest.raises(AuthError):
        _run_principal(world, run_id, monkeypatch)


def test_a_run_and_its_children_record_the_key_that_started_it(world: World):
    key_id, headers = world.key("agui:run", owner="eve")
    agent_id = world.agent()
    world.waiting_turn(headers, agent_id, "thread-c")
    parent = uuid.UUID(next(iter(world.worker.runs)))
    runs = RunStore(world.app.state.database_engine)

    child = uuid.uuid4()
    runs.create_child_agent_run(world.tenant, agent_id, 1, "x", child, parent, "step")

    assert runs.get_run_actor(world.tenant, parent).key_id == key_id
    assert runs.get_run_actor(world.tenant, child).key_id == key_id


# --------------------------------------------------------------------------- the audit log and the comment limit


def _audited(world: World) -> list[tuple[str, str, str, str]]:
    with world.app.state.database_engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text(
            "SELECT actor_subject, outcome, detail->>'name', detail->>'decision' FROM audit_log "
            "WHERE tenant_id = :t AND action = 'approval_decision' ORDER BY at"), {"t": world.tenant})]


def test_an_agui_decision_and_its_refusal_are_audited_without_the_comment(world: World):
    agent_id = world.agent()
    _, headers = world.key("agui:run")
    resume = world.waiting_turn(headers, agent_id, "thread-1")
    assert world.agui(headers, agent_id, "thread-1", "r2", resume=resume)[0] == 403
    key_id = _audited(world)[0][0]
    resume[0]["payload"]["reason"] = "a private remark"

    assert world.agui(world.h("ann"), agent_id, "thread-1", "r3", resume=resume)[0] == 200

    assert _audited(world) == [
        (key_id, "denied", "tool:call_1", "approved"), ("ann", "success", "tool:call_1", "approved"),
    ]
    with world.app.state.database_engine.connect() as conn:
        details = conn.execute(text("SELECT detail::text FROM audit_log WHERE tenant_id = :t"), {"t": world.tenant}).all()
    assert not any("private remark" in str(d[0]) for d in details)


def test_the_rest_body_limit_holds_the_longest_comment_however_it_is_escaped(world: World):
    agent_id = world.agent()
    world.waiting_turn(world.h("ann"), agent_id, "thread-1")
    run_id = next(iter(world.worker.runs))
    body = json.dumps({"comment": "\U0001f600" * 2000})  # ASCII escapes: twelve bytes a character
    done = world.client.post(
        f"{API}/runs/{run_id}/tool-approvals/call_1/approve", content=body,
        headers={**world.h("ann"), "content-type": "application/json"},
    )
    assert done.status_code == 200, done.text


@pytest.mark.parametrize("length,status", [(2000, 200), (2001, 422)])
def test_agui_and_rest_take_the_same_comment_limit(world: World, length: int, status: int):
    agent_id = world.agent()
    resume = world.waiting_turn(world.h("ann"), agent_id, "thread-1")
    resume[0]["payload"]["reason"] = "x" * length
    assert world.agui(world.h("ann"), agent_id, "thread-1", "r2", resume=resume)[0] == status
    world.waiting_turn(world.h("ann"), agent_id, "thread-2")
    run_id = list(world.worker.runs)[-1]
    rest = world.client.post(
        f"{API}/runs/{run_id}/tool-approvals/call_1/approve", json={"comment": "x" * length}, headers=world.h("ann")
    )
    assert rest.status_code == status, rest.text
