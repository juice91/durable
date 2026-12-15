"""Approving a call that connects or installs an MCP server through the Architect needs an interactive person, as a
tier 3 operation card does (docs/agents/operations.md, "Tier 3 and the interactive person"): an OAuth connection, an
`approvals:own` key and a personal key are refused; a denial needs none. No worker: the waiting approval is written
through the event log, as the worker's step does, and the call runs only after an approval is recorded."""

from __future__ import annotations

import json

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam import SignInDeclaration
from eap_run_store.secrets import SecretStore

from eap_api.deps import approval_store_of
from eap_api.services.approvals import ApprovalService, PendingDecision
from eap_api.services.errors import Forbidden

from .mcp_control_helpers import secrets_key  # noqa: F401 - fixture
from .run_helpers import requires_pg
from .test_mcp_approval_links import STUDIO, _wait
from .test_mcp_oauth_flow import PersonIdentity, api, connect, oauth_world  # noqa: F401 - fixture

pytestmark = requires_pg

CALL = "call_server"
CONNECT = {"name": "crm", "url": "https://crm.example.com/mcp", "headers": {"Authorization": "Bearer secret:crm_token"}}
INSTALL = {"catalog_name": "io.example/crm", "version": "1.0.0"}
CALLS = [
    ("architect__connect_mcp_server", CONNECT),
    ("architect.connect_mcp_server", CONNECT),
    ("architect__install_mcp_server", INSTALL),
    ("architect.install_mcp_server", INSTALL),
    # A run older than the Architect's own tools may still hold a recorded control tool call.
    ("control__mcp_server_install", INSTALL),
    ("control__mcp_server_connect", CONNECT),
]


@pytest.fixture
def signed_in(monkeypatch):
    """The test's person signs in interactively (as at a browser), decided before the app is built."""
    monkeypatch.setattr(PersonIdentity, "sign_in_declaration",
                        SignInDeclaration(personal_api_keys=True, interactive=True))


@pytest.fixture
def asking(signed_in, oauth_world, monkeypatch):  # noqa: F811
    """The Architect's tenant (`ada` an admin) with one registered server, `tickets`; `reads` records secret reads."""
    w = oauth_world
    with w.world.rest() as c:
        r = c.post("/mcp-servers", json={"name": "tickets", "url": "https://example.com/mcp"}, headers=w.person)
        assert r.status_code in (200, 201), r.text
    monkeypatch.setenv("EAP_STUDIO_URL", STUDIO)
    reads: list[str] = []
    for method in ("resolve", "resolve_reserved"):
        monkeypatch.setattr(SecretStore, method, lambda self, tenant, name: reads.append(name))
    w.reads = reads
    yield w
    with w.world.app.state.database_engine.begin() as conn:
        delete_tenant_rows(conn, w.tenant, "pending_approvals", "mcp_server_secrets", "mcp_servers")


def _key(w) -> str:
    """A tenant key that decides the approvals of the runs it starts."""
    return w.world.make_key(w.person, scopes=["mcp", "manage", "approvals:own"])


def _personal_key(w) -> str:
    r = api(w, "POST", "/api/v1/iam/me/api-keys", json={"name": "mine", "scopes": ["mcp", "manage", "approvals:own"]},
            headers=w.person)
    assert r.status_code == 201, r.text
    return r.json()["key"]


def _access(w) -> str:
    return connect(w)[0]["access_token"]  # ada, an admin, connects a chat product


CALLERS = {"connection": _access, "key": _key, "personal_key": _personal_key}


def _asks(w, monkeypatch, credential: str, tool: str, args: dict) -> str:
    """`agent.chat` by `credential` whose turn stops at the card of `tool`; the run id."""
    enqueue = w.world.fake.enqueue

    def enqueue_then_wait(options, *a):
        enqueue(options, *a)
        _wait(w.world.app, w.tenant, options["workflow_id"], "tool", CALL, tool_name=tool, args=args)

    with monkeypatch.context() as patch:
        patch.setattr(w.world.fake, "enqueue", enqueue_then_wait)
        turn = w.world.call(credential, "agent.chat", {"agent_id": w.architect_id, "message": "go", "wait_seconds": 10})
    assert not turn.is_error, turn.data
    return turn.data["run_id"]


def _decide(w, credential: str, run_id: str, decision: str = "approve"):
    return w.world.call(credential, "approvals.decide",
                        {"run_id": run_id, "kind": "tool", "key": CALL, "decision": decision})


def _rest(w, run_id: str, headers: dict, verb: str = "approve"):
    return api(w, "POST", f"/api/v1/runs/{run_id}/tool-approvals/{CALL}/{verb}", json={}, headers=headers)


def _servers(w) -> list[str]:
    return [r.name for r in w.world.sql("SELECT name FROM mcp_servers WHERE tenant_id = :t ORDER BY name", t=w.tenant)]


def _untouched(w, credential: str, run_id: str) -> None:
    """Nothing was decided or woken, nothing registered and no secret read."""
    (item,) = w.world.call(credential, "approvals.list").data["items"]
    assert (item["run_id"], item["status"], item["decision"]) == (run_id, "pending", None)
    assert not [s for s in w.world.fake.sent if s[0] == run_id]
    assert _servers(w) == ["tickets"] and w.reads == []


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("tool,args", CALLS, ids=[c[0] for c in CALLS])
def test_a_program_cannot_approve_connecting_or_installing_a_server(asking, monkeypatch, caller, tool, args):
    w = asking
    credential = CALLERS[caller](w)
    run_id = _asks(w, monkeypatch, credential, tool, args)
    refused = _decide(w, credential, run_id)
    assert refused.is_error, refused.data
    assert refused.error["code"] == "tier3_needs_person", refused.data
    assert refused.error["message"].endswith(f"Open it in Studio: {STUDIO}/approvals?approval={run_id}%3A{CALL}")
    _untouched(w, credential, run_id)


@pytest.mark.parametrize("tool,args", [CALLS[0], CALLS[2]], ids=["connect", "install"])
def test_a_signed_in_admin_approves_and_it_goes_on(asking, monkeypatch, tool, args):
    w = asking
    access = _access(w)
    run_id = _asks(w, monkeypatch, access, tool, args)
    done = _rest(w, run_id, w.person)
    assert done.status_code == 200 and done.json()["decision"] == "approved", done.text
    assert done.json()["decided_by"].endswith("ada") and [s for s in w.world.fake.sent if s[0] == run_id]
    # Once decided there is nothing left to approve: the caller is told that, not sent to Studio.
    late = _decide(w, access, run_id)
    assert late.is_error and late.error["code"] != "tier3_needs_person", late.data


def test_the_connection_may_still_deny(asking, monkeypatch):
    w = asking
    access = _access(w)
    run_id = _asks(w, monkeypatch, access, *CALLS[0])
    denied = _decide(w, access, run_id, "deny")
    assert not denied.is_error and denied.data["decision"] == "denied", denied.data


def test_a_key_cannot_approve_over_rest_or_by_resuming_the_ag_ui_run(asking, monkeypatch):
    """REST's approve route and the AG-UI `resume[]` (the batch path) refuse alike."""
    w = asking
    key = w.world.make_key(w.person, scopes=["mcp", "manage", "approvals:own", "agui:run"])
    run_id = _asks(w, monkeypatch, key, *CALLS[0])
    bearer = {"Authorization": f"Bearer {key}"}
    rest = _rest(w, run_id, bearer)
    assert rest.status_code in (401, 403), rest.text
    thread = w.world.sql("SELECT conversation_id FROM runs WHERE id = :r", r=run_id)[0].conversation_id
    resumed = api(w, "POST", f"/api/v1/ag-ui/agents/{w.architect_id}", headers=bearer, json={
        "threadId": str(thread), "runId": "resume-1", "messages": [], "tools": [], "context": [], "state": None,
        "forwardedProps": {},
        "resume": [{"interruptId": f"approval:{run_id}:tool:{CALL}", "status": "resolved",
                    "payload": {"approved": True}}],
    })
    assert resumed.status_code == 403 and "tier3_needs_person" in resumed.text, resumed.text
    _untouched(w, key, run_id)


def test_another_architect_card_that_grants_nothing_is_still_the_connections(asking, monkeypatch):
    w = asking
    access = _access(w)
    run_id = _asks(w, monkeypatch, access, "architect__publish_agent", {"id": w.architect_id})
    done = _decide(w, access, run_id)
    assert not done.is_error and done.data["decision"] == "approved", done.data


def test_changing_a_servers_state_is_no_tier_3_change(asking, monkeypatch):
    w = asking
    access = _access(w)
    run_id = _asks(w, monkeypatch, access, "architect__set_mcp_server_state", {"server": "tickets", "action": "disable"})
    done = _decide(w, access, run_id)
    assert not done.is_error and done.data["decision"] == "approved", done.data


@pytest.mark.parametrize("tool,args", [CALLS[0], CALLS[2]], ids=["connect", "install"])
def test_a_service_without_an_access_approves_neither(asking, monkeypatch, tool, args):
    """No caller to check is no interactive person."""
    w = asking
    run_id = _asks(w, monkeypatch, _access(w), tool, args)
    app = w.world.app
    run_store, event_log = app.state.run_stores
    service = ApprovalService(approval_store_of(app), event_log, app.state.run_launcher, run_store=run_store)
    with pytest.raises(Forbidden) as refused:
        service.decide(w.tenant, "someone", PendingDecision(run_id, "tool", CALL, "approved", None))
    assert refused.value.code == "tier3_needs_person"
    assert service.waits(w.tenant, run_id, "tool", CALL)
    assert service.decide(w.tenant, "someone", PendingDecision(run_id, "tool", CALL, "denied", None)).outcome == "created"
