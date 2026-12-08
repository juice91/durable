"""The whole MCP OAuth flow against the real app over HTTP: authorize, short-code consent by a signed-in person, the
token endpoint, the MCP control endpoint with the issued token (what it may and may not call), refresh rotation and
revocation. The chat product is played by this test: it holds the PKCE verifier and the poll secret."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
import pytest
from eap_iam import GROUP_IDENTITY, Principal, SignInDeclaration, register_local
from eap_iam.registry import clear_local
from eap_oauth_server import pkce
from sqlalchemy import text

from eap_api.mcp_control.instructions import ARCHITECT_INSTRUCTIONS
from eap_run_store import McpOAuthStore

from .mcp_control_helpers import _serve, secrets_key  # noqa: F401 - fixture
from .mcp_oauth_helpers import shown_user_code
from .run_helpers import requires_pg

pytestmark = requires_pg

BASE = "https://eap.example.test"
REDIRECT = "https://chat.example.test/cb"
RESOURCE = f"{BASE}/api/v1/mcp"
OAUTH = "/api/v1/mcp-oauth"
CONSENT = "/api/v1/agent-access/oauth"
COOKIE = "__Host-eap_oauth_req"
VERIFIER = "v" * 64


class PersonIdentity:
    name = "person"
    kinds = frozenset({"user"})
    sign_in_declaration = SignInDeclaration(personal_api_keys=True)

    async def authenticate(self, request):
        header = request.header("authorization") or ""
        if not header.startswith("Bearer person:"):
            return None
        _, tenant, sub = header.removeprefix("Bearer ").split(":", 2)
        return Principal(
            tenant_id=tenant, kind="user", subject=f"zitadel:{sub}", provider="zitadel", extra={"email": f"{sub}@example.test"}
        )


@pytest.fixture
def oauth_world(monkeypatch):
    monkeypatch.setenv("EAP_AUTH_MODE", "production")
    monkeypatch.setenv("EAP_IAM_IDENTITY", "person,apikey")
    monkeypatch.setenv("EAP_IAM_POLICY", "openaccess")
    monkeypatch.setenv("EAP_IAM_ALLOW_TRANSITIONAL", "1")
    for name in ("EAP_IAM_MEMBERSHIP", "EAP_ZITADEL_PROJECT_ID", "EAP_ZITADEL_ORG_TENANT_MAP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EAP_EXTERNAL_BASE_URL", BASE)
    monkeypatch.setenv("EAP_MCP_OAUTH_ENABLED", "true")
    monkeypatch.setenv("EAP_MCP_OAUTH_CLIENT_ADMINS", "zitadel:ada")
    clear_local()
    register_local(GROUP_IDENTITY, "person", lambda ctx: PersonIdentity())
    generator = _serve()
    world = next(generator)
    store = McpOAuthStore(world.app.state.database_engine)
    client = store.create_client(
        name="Chat", redirect_uris=[REDIRECT], auth_method="none", client_secret_hash=None, allowed_scopes=["architect"]
    )
    tenant, _ = world.tenant_of()
    person = {"Authorization": f"Bearer person:{tenant}:ada"}
    other = {"Authorization": f"Bearer person:{tenant}:bo"}
    architect_id = world.publish_agent(person)
    world.sql("UPDATE agents SET builtin = true, slug = 'architect' WHERE id = :i", i=architect_id)
    try:
        yield SimpleNamespace(
            world=world, store=store, client=client, tenant=tenant, person=person, other=other, architect_id=architect_id
        )
    finally:
        for table in ("mcp_oauth_tokens", "mcp_oauth_codes"):
            world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=tenant)
        world.sql("DELETE FROM mcp_oauth_requests WHERE client_id = :c", c=client.id)
        world.sql("DELETE FROM mcp_oauth_grants WHERE client_id = :c", c=client.id)
        world.sql("DELETE FROM mcp_oauth_clients WHERE id = :c", c=client.id)
        for table in ("pending_approvals", "runs", "conversations", "agent_versions", "agents", "audit_log"):
            try:
                world.sql(f"DELETE FROM {table} WHERE tenant_id = :t", t=tenant)
            except Exception:  # noqa: BLE001 - cleanup only; the world removes what is left
                pass
        for step in generator:
            pass
        clear_local()


def api(w, method, path, **kw):
    return httpx.request(method, w.world.base + path, timeout=30, **kw)


def connect(w, *, who=None, state="st-1"):
    """Authorize, approve by code as a person, and exchange: `(tokens, grant_id)`."""
    who = who or w.person
    page = api(w, "GET", f"{OAUTH}/authorize", params=dict(
        response_type="code", client_id=w.client.id, redirect_uri=REDIRECT, state=state, scope="architect",
        code_challenge=pkce.challenge_for(VERIFIER), code_challenge_method="S256", resource=RESOURCE,
    ))
    assert page.status_code == 200, page.text
    code = shown_user_code(page.text)
    poll = re.search(r"poll='\+encodeURIComponent\('([^']+)'\)", page.text).group(1)
    request_id = re.search(r"/requests/([^/]+)/status", page.text).group(1)
    cookie = re.search(rf"{COOKIE}=([^;]+)", page.headers["set-cookie"]).group(1)
    seen = api(w, "POST", f"{CONSENT}/requests/lookup", json={"code": code}, headers={**who, "Cookie": f"{COOKIE}={cookie}"})
    assert seen.status_code == 200 and seen.json()["same_browser"] is True, seen.text
    done = api(w, "POST", f"{CONSENT}/requests/{seen.json()['request_id']}/approve", json={"scopes": ["architect"]}, headers=who)
    assert done.status_code == 201, done.text
    status = api(w, "GET", f"{OAUTH}/requests/{request_id}/status", params={"poll": poll}).json()
    assert status["state"] == "approved"
    query = parse_qs(urlsplit(status["redirect_to"]).query)
    assert query["state"] == [state] and query["iss"] == [f"{BASE}/api/v1/mcp-oauth"]
    issued = api(w, "POST", f"{OAUTH}/token", data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT, "client_id": w.client.id,
        "code_verifier": VERIFIER, "resource": RESOURCE,
    })
    assert issued.status_code == 200, issued.text
    return issued.json(), done.json()["grant_id"]


def refresh(w, token):
    return api(w, "POST", f"{OAUTH}/token", data={"grant_type": "refresh_token", "client_id": w.client.id, "refresh_token": token})


def mcp_initialize(w, access):
    reply = api(w, "POST", "/api/v1/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "chat", "version": "1"}}},
        headers={"Authorization": f"Bearer {access}", "Accept": "application/json, text/event-stream"})
    return reply


def test_chat_product_connects_approves_by_code_and_chats_with_the_architect(oauth_world):
    w = oauth_world
    issued, grant_id = connect(w)
    access = issued["access_token"]

    hello = mcp_initialize(w, access)
    assert hello.status_code == 200, hello.text
    body = next(line[6:] for line in hello.text.splitlines() if line.startswith("data: ")) if "data: " in hello.text else hello.text
    assert json.loads(body)["result"]["instructions"] == ARCHITECT_INSTRUCTIONS

    chat = w.world.call(access, "agent.chat", {"agent_id": w.architect_id, "message": "hello", "wait_seconds": 0})
    assert not chat.is_error, chat.data
    (conversation,) = w.world.sql("SELECT oauth_grant_id FROM conversations WHERE id = :c", c=chat.data["conversation_id"])
    assert conversation[0] == grant_id
    read = w.world.call(access, "agent.list")
    assert not read.is_error, read.data
    assert w.architect_id in [a["id"] for a in read.data["items"]]
    refused = w.world.call(access, "agent.save_draft", {"spec": {}})
    assert refused.is_error and refused.error["code"] == "scope_required"
    assert api(w, "GET", "/api/v1/agents", headers={"Authorization": f"Bearer {access}"}).status_code == 401  # not a people route

    renewed = refresh(w, issued["refresh_token"])
    assert renewed.status_code == 200 and renewed.json()["access_token"] != access
    stale = refresh(w, issued["refresh_token"])
    assert stale.status_code == 400 and stale.json()["error"] == "invalid_grant"
    # Replayed inside the 60 s grace: refused, the grant lives on.
    assert not w.world.call(renewed.json()["access_token"], "approvals.list").is_error


def test_a_grants_conversations_are_its_own_while_any_grant_reads_the_run(oauth_world):
    w = oauth_world
    mine, _ = connect(w)
    theirs, _ = connect(w, who=w.other, state="st-2")
    first = w.world.call(mine["access_token"], "agent.chat", {"agent_id": w.architect_id, "message": "one", "wait_seconds": 0})
    assert not first.is_error, first.data
    again = w.world.call(theirs["access_token"], "agent.chat", {
        "agent_id": w.architect_id, "message": "two", "conversation_id": first.data["conversation_id"], "wait_seconds": 0,
    })
    assert again.is_error and again.error["code"] == "not_found"

    async def report(token):
        async with w.world.session(token) as client:
            try:
                return str(await client.read_resource(f"pydanticos://runs/{first.data['run_id']}/report"))
            except Exception as error:  # noqa: BLE001
                return str(error)

    assert "status" in asyncio.run(report(theirs["access_token"]))
    assert "status" in asyncio.run(report(mine["access_token"]))


def test_narrowing_a_clients_scopes_narrows_its_connections_at_the_next_request(oauth_world):
    w = oauth_world
    issued, _ = connect(w)
    access = issued["access_token"]
    patched = api(w, "PATCH", f"/api/v1/platform/oauth-clients/{w.client.id}", json={"allowed_scopes": ["mcp"]}, headers=w.person)
    assert patched.status_code == 200, patched.text

    assert not w.world.call(access, "agent.list").is_error  # `mcp` stays: the connection still reads
    chat = w.world.call(access, "agent.chat", {"agent_id": w.architect_id, "message": "hello", "wait_seconds": 0})
    assert chat.is_error and chat.error["code"] == "scope_required"
    # Narrowing never hands a connection the read that is withheld from connected chat products.
    check = w.world.call(access, "settings.connection.check", {"connection_id": "x"})
    assert check.is_error and check.error["code"] == "scope_required", check.data
    assert refresh(w, issued["refresh_token"]).status_code == 200


def test_deleting_the_client_fails_the_next_request_of_its_connections(oauth_world):
    w = oauth_world
    issued, _ = connect(w)
    access = issued["access_token"]
    assert not w.world.call(access, "approvals.list").is_error
    assert api(w, "DELETE", f"/api/v1/platform/oauth-clients/{w.client.id}", headers=w.person).status_code == 204
    after = api(w, "POST", "/api/v1/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers={"Authorization": f"Bearer {access}", "Accept": "application/json, text/event-stream"})
    assert after.status_code == 401
    assert refresh(w, issued["refresh_token"]).json()["error"] == "invalid_client"


def test_revoking_the_grant_fails_the_next_request(oauth_world):
    w = oauth_world
    issued, grant_id = connect(w)
    access = issued["access_token"]
    assert not w.world.call(access, "approvals.list").is_error
    listed = api(w, "GET", f"{CONSENT}/grants", headers=w.person).json()["items"]
    assert [g["id"] for g in listed] == [grant_id]
    assert api(w, "DELETE", f"{CONSENT}/grants/{grant_id}", headers=w.person).status_code == 204
    after = api(w, "POST", "/api/v1/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers={"Authorization": f"Bearer {access}", "Accept": "application/json, text/event-stream"})
    assert after.status_code == 401
    assert refresh(w, issued["refresh_token"]).json()["error"] == "invalid_grant"
    (key,) = w.world.sql("SELECT revoked_at FROM api_keys WHERE tenant_id = :t AND oauth_grant_id = :g", t=w.tenant, g=grant_id)
    assert key[0] is not None
