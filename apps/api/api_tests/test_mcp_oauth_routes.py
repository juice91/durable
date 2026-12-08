"""The HTTP surface of MCP OAuth: discovery documents, the authorize page, the status poll, the token and revoke
endpoints, the person-only consent routes, the platform's clients, the address limiter, and what the access log keeps."""

from __future__ import annotations

import logging
import re
import uuid
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam import GROUP_IDENTITY, GROUP_POLICY, Principal, SignInDeclaration, register_local
from eap_iam.registry import clear_local
from eap_oauth_server import pkce, tokens
from fastapi.testclient import TestClient
from sqlalchemy import text

from eap_api.app import create_app
from eap_run_store import McpOAuthStore

from .mcp_oauth_helpers import shown_user_code
from .run_helpers import PG_URL, hard_timeout, requires_pg

pytestmark = requires_pg

BASE = "https://eap.example.test"
API = "/api/v1"
OAUTH = f"{API}/mcp-oauth"
CONSENT = f"{API}/agent-access/oauth"
CLIENTS = f"{API}/platform/oauth-clients"
REDIRECT = "https://chat.example.test/cb"
VERIFIER = "v" * 64
COOKIE = "__Host-eap_oauth_req"


class PersonIdentity:
    """`Authorization: Bearer person:<tenant>:<name>` is a signed-in person of the tenant."""

    name = "person"
    kinds = frozenset({"user"})
    sign_in_declaration = SignInDeclaration(personal_api_keys=True)

    async def authenticate(self, request):
        header = request.header("authorization") or ""
        if not header.startswith("Bearer person:"):
            return None
        _, tenant, sub = header.removeprefix("Bearer ").split(":", 2)
        return Principal(
            tenant_id=tenant, kind="user", subject=f"zitadel:{sub}", provider="zitadel",
            extra={"email": f"{sub}@example.test"},
        )


def build(monkeypatch, *, enabled=True, identity=None, policy=None, **env):
    from eap_secrets import KEY_ENV, generate_key

    monkeypatch.setenv(KEY_ENV, generate_key())
    monkeypatch.setenv("EAP_AUTH_MODE", "production")
    monkeypatch.setenv("EAP_IAM_IDENTITY", "person,apikey")
    monkeypatch.setenv("EAP_IAM_POLICY", "openaccess")
    monkeypatch.setenv("EAP_IAM_ALLOW_TRANSITIONAL", "1")
    for name in ("EAP_IAM_MEMBERSHIP", "EAP_ZITADEL_PROJECT_ID", "EAP_ZITADEL_ORG_TENANT_MAP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EAP_EXTERNAL_BASE_URL", BASE)
    monkeypatch.setenv("EAP_MCP_OAUTH_ENABLED", "true" if enabled else "false")
    monkeypatch.setenv("EAP_MCP_OAUTH_CLIENT_ADMINS", "zitadel:root")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    clear_local()
    register_local(GROUP_IDENTITY, "person", lambda ctx: (identity or PersonIdentity)())
    if policy is not None:
        register_local(GROUP_POLICY, policy.name, lambda ctx: policy())
    tenant = f"t{uuid.uuid4().hex[:10]}"
    app = create_app(database_url=PG_URL)
    return app, tenant


@pytest.fixture(autouse=True)
def _guard_time():
    with hard_timeout(120):
        yield
    clear_local()


@pytest.fixture
def web(monkeypatch):
    app, tenant = build(monkeypatch)
    engine = app.state.database_engine
    store = McpOAuthStore(engine)
    client = store.create_client(
        name="Chat", redirect_uris=[REDIRECT], auth_method="none", client_secret_hash=None, allowed_scopes=["architect"]
    )
    with TestClient(app, client=("10.42.0.9", 40000)) as http:
        yield SimpleNamespace(http=http, tenant=tenant, client=client, app=app, store=store)
    with engine.begin() as conn:
        for table in ("mcp_oauth_tokens", "mcp_oauth_codes"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant})
        conn.execute(text("DELETE FROM mcp_oauth_requests WHERE client_id = :c"), {"c": client.id})
        conn.execute(text("DELETE FROM mcp_oauth_grants WHERE client_id = :c"), {"c": client.id})
        conn.execute(text("DELETE FROM mcp_oauth_clients WHERE client_secret_hash IS NOT NULL OR id = :c"), {"c": client.id})
        delete_tenant_rows(conn, tenant, "api_keys", "audit_log")
    engine.dispose()


def person(web, name="ada"):
    return {"Authorization": f"Bearer person:{web.tenant}:{name}"}


def authorize_params(web, **over):
    base = dict(
        response_type="code", client_id=web.client.id, redirect_uri=REDIRECT, state="st-1", scope="architect",
        code_challenge=pkce.challenge_for(VERIFIER), code_challenge_method="S256", resource=f"{BASE}/api/v1/mcp",
    )
    return {**base, **over}


def start(web):
    page = web.http.get(f"{OAUTH}/authorize", params=authorize_params(web))
    assert page.status_code == 200, page.text
    code = shown_user_code(page.text)
    poll = re.search(r"poll='\+encodeURIComponent\('([^']+)'\)", page.text).group(1)
    request_id = re.search(r"/requests/([^/]+)/status", page.text).group(1)
    cookie = page.cookies.get(COOKIE) or re.search(rf"{COOKIE}=([^;]+)", page.headers["set-cookie"]).group(1)
    return SimpleNamespace(page=page, code=code, poll=poll, request_id=request_id, cookie=cookie)


def approved_redirect(web, started, name="ada"):
    """Approved in the browser that opened the authorize page: the redirect comes with the approve answer."""
    seen = web.http.post(
        f"{CONSENT}/requests/lookup", json={"code": started.code}, headers={**person(web, name), "Cookie": f"{COOKIE}={started.cookie}"}
    )
    assert seen.status_code == 200, seen.text
    done = web.http.post(
        f"{CONSENT}/requests/{seen.json()['request_id']}/approve", json={"scopes": ["architect"]},
        headers={**person(web, name), "Cookie": f"{COOKIE}={started.cookie}"},
    )
    assert done.status_code == 201, done.text
    return seen.json(), done.json(), done.json()["redirect_to"]


def poll_status(web, started):
    return web.http.get(f"{OAUTH}/requests/{started.request_id}/status", params={"poll": started.poll}).json()


def decide(web, started, what, *, cookie, **body):
    """`approve` or `deny` after typing the code, with the given authorize-page cookie (None: another browser)."""
    headers = dict(person(web))
    if cookie is not None:
        headers["Cookie"] = f"{COOKIE}={cookie}"
    seen = web.http.post(f"{CONSENT}/requests/lookup", json={"code": started.code}, headers=headers)
    assert seen.status_code == 200, seen.text
    return web.http.post(f"{CONSENT}/requests/{seen.json()['request_id']}/{what}", headers=headers, json=body or None)


# ---------------------------------------------------------------------------------------------------- discovery


def test_the_discovery_documents_name_the_resource_the_issuer_and_the_endpoints(web):
    for path in (f"{OAUTH}/protected-resource", "/.well-known/oauth-protected-resource/api/v1/mcp"):
        doc = web.http.get(path).json()
        assert doc["resource"] == f"{BASE}/api/v1/mcp" and doc["authorization_servers"] == [f"{BASE}/api/v1/mcp-oauth"]
        assert doc["scopes_supported"] == ["architect"]
    for path in (
        f"{OAUTH}/.well-known/oauth-authorization-server", f"{OAUTH}/.well-known/openid-configuration",
        "/.well-known/oauth-authorization-server/api/v1/mcp-oauth",
    ):
        doc = web.http.get(path).json()
        assert doc["issuer"] == f"{BASE}/api/v1/mcp-oauth"
        assert doc["authorization_endpoint"].endswith("/mcp-oauth/authorize") and doc["token_endpoint"].endswith("/mcp-oauth/token")
        assert doc["code_challenge_methods_supported"] == ["S256"]
        assert "client_secret_basic" in doc["token_endpoint_auth_methods_supported"]


def test_while_off_nothing_is_served_and_the_consent_routes_say_not_enabled(monkeypatch):
    app, tenant = build(monkeypatch, enabled=False)
    with TestClient(app, client=("10.42.0.9", 40000)) as http:
        assert http.get(f"{OAUTH}/protected-resource").status_code == 404
        assert http.get("/.well-known/oauth-protected-resource/api/v1/mcp").status_code == 404
        assert http.get(f"{OAUTH}/authorize").status_code == 404
        assert http.post(f"{OAUTH}/token", data={"grant_type": "refresh_token"}).status_code == 404
        refused = http.post(f"{CONSENT}/requests/lookup", json={"code": "AAAA-AAAA"}, headers={"Authorization": f"Bearer person:{tenant}:ada"})
        assert refused.status_code == 404 and refused.json()["detail"]["code"] == "not_enabled"
        assert http.get(CLIENTS, headers={"Authorization": f"Bearer person:{tenant}:ada"}).status_code == 404
        for path in (f"{CONSENT}/grants", f"{CONSENT}/grants?all=true", f"{CONSENT}/grants/og_x"):
            call = http.delete if path.endswith("og_x") else http.get
            off = call(path, headers={"Authorization": f"Bearer person:{tenant}:ada"})
            assert off.status_code == 404 and off.json()["detail"]["code"] == "not_enabled", path
    app.state.database_engine.dispose()


# ---------------------------------------------------------------------------------------------------- authorize


def test_an_unregistered_redirect_uri_is_an_error_page_and_never_a_redirect(web):
    r = web.http.get(f"{OAUTH}/authorize", params=authorize_params(web, redirect_uri="https://evil.example.test/cb"), follow_redirects=False)
    assert r.status_code == 400 and "location" not in r.headers and "text/html" in r.headers["content-type"]
    assert "evil.example.test" not in r.text


def test_a_plain_challenge_redirects_with_the_error_the_state_and_the_issuer(web):
    r = web.http.get(f"{OAUTH}/authorize", params=authorize_params(web, code_challenge_method="plain"), follow_redirects=False)
    assert r.status_code == 302
    where = urlsplit(r.headers["location"])
    query = parse_qs(where.query)
    assert f"{where.scheme}://{where.netloc}{where.path}" == REDIRECT
    assert query["error"] == ["invalid_request"] and query["state"] == ["st-1"] and query["iss"] == [f"{BASE}/api/v1/mcp-oauth"]


def test_the_authorize_page_shows_the_code_and_is_locked_down(web):
    page = web.http.get(f"{OAUTH}/authorize", params=authorize_params(web))
    assert page.status_code == 200 and shown_user_code(page.text)
    csp = page.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp and "script-src 'nonce-" in csp
    nonce = re.search(r"nonce-([^';]+)", csp).group(1)
    assert f'<script nonce="{nonce}">' in page.text and "<script src=" not in page.text
    assert page.headers["x-frame-options"] == "DENY" and page.headers["cache-control"] == "no-store"
    cookie = page.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=") and {"Secure", "HttpOnly", "SameSite=lax", "Path=/", "Max-Age=600"} <= {
        part.strip() for part in cookie.split(";")
    } | {part.strip() for part in cookie.replace("samesite", "SameSite").split(";")}
    assert "/connect/approve?request=" in page.text and "Approve in this browser" in page.text


def test_a_nonce_that_spells_a_code_is_not_taken_for_the_user_code(web, monkeypatch):
    """The page carries its random CSP nonce before the code, and a nonce may spell one: read the code's own element."""
    from eap_api.routes import mcp_oauth

    monkeypatch.setattr(mcp_oauth, "new_nonce", lambda: "wuPQK6j2ABCD-EFGHtYHpg")
    started = start(web)
    assert started.code != "ABCD-EFGH"
    view, _, _ = approved_redirect(web, started)
    assert view["request_id"] == started.request_id


def test_the_status_poll_needs_the_secret(web):
    started = start(web)
    assert web.http.get(f"{OAUTH}/requests/{started.request_id}/status").status_code == 404
    pending = web.http.get(f"{OAUTH}/requests/{started.request_id}/status", params={"poll": started.poll})
    assert pending.json() == {"state": "pending", "redirect_to": None} and pending.headers["cache-control"] == "no-store"
    assert web.http.get(f"{OAUTH}/requests/{started.request_id}/status", params={"poll": "x" * 43}).json()["state"] == "expired"


# --------------------------------------------------------------------------------- the way back to the app


def test_the_approve_button_leaves_the_waiting_page_open(web):
    page = start(web).page.text
    (link,) = re.findall(r'<a class="button"[^>]*>', page)
    assert 'target="_blank"' in link and 'rel="noopener noreferrer"' in link
    # The page says where the connection went when the approver took it, and stops once the app has it.
    assert "s.state==='approved'" in page and "s.state==='done'" in page


def test_only_the_browser_of_the_request_is_given_the_redirect_on_approve(web):
    started = start(web)
    done = decide(web, started, "approve", cookie=started.cookie, scopes=["architect"])
    assert done.status_code == 201 and done.headers["cache-control"] == "no-store"
    query = parse_qs(urlsplit(done.json()["redirect_to"]).query)
    assert done.json()["redirect_to"].startswith(f"{REDIRECT}?") and query["code"]
    assert query["state"] == ["st-1"] and query["iss"] == [f"{BASE}/api/v1/mcp-oauth"]
    assert poll_status(web, started) == {"state": "approved", "redirect_to": None}


@pytest.mark.parametrize("cookie", [None, "forged", "another request's"])
def test_another_browser_gets_no_redirect_and_the_waiting_page_delivers_it(web, cookie):
    started = start(web)
    if cookie == "another request's":
        cookie = start(web).cookie
    done = decide(web, started, "approve", cookie=cookie, scopes=["architect"])
    assert done.status_code == 201 and done.json()["redirect_to"] is None
    state = poll_status(web, started)
    assert state["state"] == "approved" and state["redirect_to"].startswith(f"{REDIRECT}?code=")


def test_deny_in_the_same_browser_answers_with_the_access_denied_redirect(web):
    started = start(web)
    done = decide(web, started, "deny", cookie=started.cookie)
    assert done.status_code == 200 and done.headers["cache-control"] == "no-store"
    assert done.json() == {"redirect_to": poll_status(web, started)["redirect_to"]}
    assert parse_qs(urlsplit(done.json()["redirect_to"]).query)["error"] == ["access_denied"]


def test_deny_from_another_browser_stays_a_204(web):
    started = start(web)
    done = decide(web, started, "deny", cookie=None)
    assert done.status_code == 204 and not done.content
    assert poll_status(web, started)["state"] == "denied"


# ---------------------------------------------------------------------------------------------- the whole flow


def test_connect_exchange_refresh_and_revoke_over_http(web):
    started = start(web)
    view, done, redirect = approved_redirect(web, started)
    assert view["client_name"] == "Chat" and view["same_browser"] is True and view["scopes"] == ["architect"]
    query = parse_qs(urlsplit(redirect).query)
    assert query["state"] == ["st-1"] and query["iss"] == [f"{BASE}/api/v1/mcp-oauth"]
    exchange = web.http.post(f"{OAUTH}/token", data={
        "grant_type": "authorization_code", "code": query["code"][0], "redirect_uri": REDIRECT,
        "client_id": web.client.id, "code_verifier": VERIFIER, "resource": f"{BASE}/api/v1/mcp",
    })
    assert exchange.status_code == 200 and exchange.headers["cache-control"] == "no-store"
    issued = exchange.json()
    assert issued["token_type"] == "Bearer" and issued["scope"] == "architect" and issued["expires_in"] <= 900
    assert tokens.looks_like_access_token(issued["access_token"])
    renewed = web.http.post(f"{OAUTH}/token", data={
        "grant_type": "refresh_token", "client_id": web.client.id, "refresh_token": issued["refresh_token"],
    })
    assert renewed.status_code == 200 and renewed.json()["refresh_token"] != issued["refresh_token"]
    mine = web.http.get(f"{CONSENT}/grants", headers=person(web)).json()["items"]
    assert [g["id"] for g in mine] == [done["grant_id"]] and mine[0]["scopes"] == ["architect"]
    assert web.http.post(f"{OAUTH}/revoke", data={"token": renewed.json()["access_token"]}).status_code == 200
    assert web.http.post(f"{OAUTH}/revoke", data={"token": "nonsense"}).status_code == 200
    assert web.http.get(f"{CONSENT}/grants", headers=person(web)).json()["items"][0]["revoked_at"] is not None


def test_an_owner_revokes_a_connection_and_the_connection_is_listed_for_nobody_else(web):
    started = start(web)
    _, done, _ = approved_redirect(web, started)
    assert web.http.get(f"{CONSENT}/grants", headers=person(web, "bo")).json()["items"] == []
    # (Under the transitional policy everyone is an admin, who may also revoke: the non-admin refusal is in the service test.)
    assert web.http.delete(f"{CONSENT}/grants/{done['grant_id']}", headers=person(web)).status_code == 204
    assert web.http.delete(f"{CONSENT}/grants/og_unknown", headers=person(web)).status_code == 404


def test_the_own_list_names_the_client_and_the_backing_key_and_never_shows_another_persons_grant(web):
    _, done, _ = approved_redirect(web, start(web), "ada")
    _, other, _ = approved_redirect(web, start(web), "bo")
    mine = web.http.get(f"{CONSENT}/grants", headers=person(web, "ada")).json()["items"]
    assert [g["id"] for g in mine] == [done["grant_id"]]
    assert mine[0]["client_name"] == "Chat" and mine[0]["backing_key_id"] and mine[0]["scopes"] == ["architect"]
    assert mine[0]["revoked_at"] is None and mine[0]["expires_at"] and "token" not in str(mine[0]).lower()
    assert other["grant_id"] not in web.http.get(f"{CONSENT}/grants", headers=person(web, "ada")).text
    # `all` is an admin's view, not a way to see more: the person-only routes ignore a false value.
    assert web.http.get(f"{CONSENT}/grants?all=false", headers=person(web, "bo")).json()["items"][0]["id"] == other["grant_id"]


def test_the_admin_list_has_every_persons_connection_with_what_the_screen_needs(web):
    _, ada, _ = approved_redirect(web, start(web), "ada")
    _, bo, _ = approved_redirect(web, start(web), "bo")
    assert web.http.delete(f"{CONSENT}/grants/{bo['grant_id']}", headers=person(web, "bo")).status_code == 204
    everyone = web.http.get(f"{CONSENT}/grants?all=true", headers=person(web, "root"))
    assert everyone.status_code == 200 and everyone.headers.get("cache-control") != "public"
    rows = {g["id"]: g for g in everyone.json()["items"]}
    assert set(rows) == {ada["grant_id"], bo["grant_id"]}
    assert rows[ada["grant_id"]]["display_name"] and rows[ada["grant_id"]]["client_name"] == "Chat"
    assert rows[ada["grant_id"]]["revoked_at"] is None and rows[bo["grant_id"]]["revoked_at"] is not None
    assert rows[ada["grant_id"]]["backing_key_id"] != rows[bo["grant_id"]]["backing_key_id"]
    assert rows[ada["grant_id"]]["created_at"] and rows[ada["grant_id"]]["expires_at"]


class AdminsManageKeys:
    """A role-aware policy: only an admin may touch API keys; everything else is open (editors write)."""

    name = "rolepolicy"
    transitional = False
    features: frozenset[str] = frozenset()

    async def check(self, principal, action, resource):
        from eap_iam import Decision

        return Decision(allowed=resource.kind != "api_key" or "admin" in principal.roles, reason="t")

    async def check_many(self, principal, action, resources):
        return {str(r.id): await self.check(principal, action, r) for r in resources}

    async def filter_ids(self, principal, action, kind, candidate_ids=None):
        from eap_iam import All

        return All()

    async def register_resource(self, resource, creator=None, parent=None):
        return None

    async def unregister_resource(self, resource):
        return None


class RoleIdentity(PersonIdentity):
    async def authenticate(self, request):
        found = await super().authenticate(request)
        if found is None:
            return None
        sub = found.subject.removeprefix("zitadel:")
        return found.model_copy(update={"roles": frozenset({"admin"} if sub.startswith("root") else {"editor"})})


def test_the_admin_list_is_refused_to_a_non_admin_and_the_own_list_still_works(monkeypatch):
    app, tenant = build(monkeypatch, identity=RoleIdentity, policy=AdminsManageKeys, EAP_IAM_POLICY="rolepolicy")
    with TestClient(app, client=("10.42.0.9", 40000)) as http:
        ada, root = (f"Bearer person:{tenant}:{n}" for n in ("ada", "root"))
        refused = http.get(f"{CONSENT}/grants", params={"all": "true"}, headers={"Authorization": ada})
        assert refused.status_code == 403 and "ada" not in refused.text
        assert http.get(f"{CONSENT}/grants", headers={"Authorization": ada}).json() == {"items": []}
        assert http.get(f"{CONSENT}/grants", params={"all": "true"}, headers={"Authorization": root}).json() == {"items": []}
        # Client admin needs the platform list AND a tenant admin: the editor is refused either way.
        assert http.get(CLIENTS, headers={"Authorization": ada}).status_code == 403
    app.state.database_engine.dispose()


def test_an_admin_who_ends_anothers_connection_is_recorded_as_an_admin(web):
    _, ada, _ = approved_redirect(web, start(web), "ada")
    assert web.http.delete(f"{CONSENT}/grants/{ada['grant_id']}", headers=person(web, "root")).status_code == 204
    grant = web.store.get_grant(web.tenant, ada["grant_id"])
    assert grant.revoked_at is not None and grant.revoked_by == "zitadel:root" and grant.revoke_reason == "revoked by an admin"
    _, bo, _ = approved_redirect(web, start(web), "bo")
    assert web.http.delete(f"{CONSENT}/grants/{bo['grant_id']}", headers=person(web, "bo")).status_code == 204
    assert web.store.get_grant(web.tenant, bo["grant_id"]).revoke_reason == "revoked by its owner"


def test_the_key_list_marks_a_backing_key_and_revoking_it_ends_the_connection(web):
    _, done, _ = approved_redirect(web, start(web), "ada")
    made = web.http.post(f"{API}/api-keys", json={"name": "ordinary"}, headers=person(web, "root"))
    assert made.status_code == 201
    keys = {k["id"]: k for k in web.http.get(f"{API}/api-keys", headers=person(web, "root")).json()["items"]}
    backing = keys[web.store.get_grant(web.tenant, done["grant_id"]).backing_key_id]
    assert backing["oauth_grant_id"] == done["grant_id"] and backing["oauth_active_grants"] == 1
    assert keys[made.json()["id"]]["oauth_grant_id"] is None and keys[made.json()["id"]]["oauth_active_grants"] == 0
    assert web.http.delete(f"{API}/api-keys/{backing['id']}", headers=person(web, "root")).status_code == 204
    after = {k["id"]: k for k in web.http.get(f"{API}/api-keys", headers=person(web, "root")).json()["items"]}
    assert after[backing["id"]]["status"] == "revoked" and after[backing["id"]]["oauth_active_grants"] == 0
    # The connection list agrees: the grant is revoked (by the key's revocation), not still "active".
    row = web.http.get(f"{CONSENT}/grants", headers=person(web, "ada")).json()["items"][0]
    assert row["revoked_at"] is not None
    assert web.store.get_grant(web.tenant, done["grant_id"]).revoke_reason == "key_revoked"


def test_a_second_approval_is_a_conflict_and_a_denial_ends_the_request(web):
    started = start(web)
    seen, _, _ = approved_redirect(web, started)
    again = web.http.post(f"{CONSENT}/requests/{seen['request_id']}/approve", json={"scopes": ["architect"]}, headers=person(web))
    assert again.status_code == 409 and again.json()["code"] == "request_already_decided"
    other = start(web)
    seen = web.http.post(f"{CONSENT}/requests/lookup", json={"code": other.code}, headers=person(web)).json()
    assert web.http.post(f"{CONSENT}/requests/{seen['request_id']}/deny", headers=person(web)).status_code == 204
    state = web.http.get(f"{OAUTH}/requests/{other.request_id}/status", params={"poll": other.poll}).json()
    assert state["state"] == "denied" and "error=access_denied" in state["redirect_to"]


# ---------------------------------------------------------------------------------------------------- token


def test_token_errors_have_the_rfc_body_and_say_nothing_about_the_request(web):
    bad = web.http.post(f"{OAUTH}/token", data={"grant_type": "authorization_code", "client_id": web.client.id, "code": "x", "code_verifier": VERIFIER})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant" and set(bad.json()) == {"error", "error_description"}
    unknown = web.http.post(f"{OAUTH}/token", data={"grant_type": "refresh_token", "client_id": "oc_nope", "refresh_token": "x"})
    assert unknown.status_code == 401 and unknown.json()["error"] == "invalid_client"
    assert unknown.headers["www-authenticate"].startswith("Basic")
    assert web.http.post(f"{OAUTH}/token", data={"grant_type": "refresh_token"}).json()["error"] == "invalid_client"
    assert web.http.post(f"{OAUTH}/token", data={"grant_type": "password", "client_id": web.client.id}).json()["error"] == "unsupported_grant_type"


def test_a_repeated_parameter_or_a_json_body_is_invalid_request(web):
    repeated = web.http.post(
        f"{OAUTH}/token", content="grant_type=refresh_token&grant_type=refresh_token",
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    assert repeated.status_code == 400 and repeated.json()["error"] == "invalid_request"
    assert web.http.post(f"{OAUTH}/token", json={"grant_type": "refresh_token"}).json()["error"] == "invalid_request"


# ---------------------------------------------------------------------------------------------------- consent


def test_the_consent_routes_need_a_signed_in_person(web):
    assert web.http.post(f"{CONSENT}/requests/lookup", json={"code": "AAAA-AAAA"}).status_code == 401
    assert web.http.get(f"{CONSENT}/grants").status_code == 401
    created = web.http.post(f"{API}/api-keys", json={"name": "ci"}, headers=person(web))
    key = created.json().get("key") if created.status_code == 201 else None
    if key:  # an API key is not a person: refused at authentication on a people route
        assert web.http.post(f"{CONSENT}/requests/lookup", json={"code": "AAAA-AAAA"}, headers={"Authorization": f"Bearer {key}"}).status_code in (401, 403)


def test_an_unknown_code_is_404_and_ten_of_them_lock_the_person_out(web):
    for _ in range(10):
        r = web.http.post(f"{CONSENT}/requests/lookup", json={"code": "AAAA-AAAA"}, headers=person(web))
        assert r.status_code == 404 and r.json()["code"] == "request_not_found"
    locked = web.http.post(f"{CONSENT}/requests/lookup", json={"code": "AAAA-AAAA"}, headers=person(web))
    assert locked.status_code == 429 and locked.json()["code"] == "locked_out"


def test_the_same_browser_fact_comes_from_the_cookie_not_from_the_caller(web):
    started = start(web)
    other_browser = web.http.post(f"{CONSENT}/requests/lookup", json={"code": started.code}, headers=person(web))
    assert other_browser.json()["same_browser"] is False
    forged = web.http.post(f"{CONSENT}/requests/lookup", json={"code": started.code}, headers={**person(web), "Cookie": f"{COOKIE}=forged"})
    assert forged.json()["same_browser"] is False
    same = web.http.post(f"{CONSENT}/requests/lookup", json={"code": started.code}, headers={**person(web), "Cookie": f"{COOKIE}={started.cookie}"})
    assert same.json()["same_browser"] is True


def test_the_request_can_be_found_by_id_from_the_browser_that_opened_the_page(web):
    started = start(web)
    by_id = web.http.post(
        f"{CONSENT}/requests/lookup", json={"request_id": started.request_id},
        headers={**person(web), "Cookie": f"{COOKIE}={started.cookie}"},
    )
    assert by_id.status_code == 200 and by_id.json()["request_id"] == started.request_id
    assert web.http.post(f"{CONSENT}/requests/lookup", json={"request_id": started.request_id}, headers=person(web)).status_code == 404


# --------------------------------------------------------------------------------------------------- clients


def test_only_a_listed_operator_registers_clients_and_the_secret_is_shown_once(web):
    refused = web.http.post(CLIENTS, json={"name": "X", "redirect_uris": [REDIRECT]}, headers=person(web, "ada"))
    assert refused.status_code == 403
    made = web.http.post(
        CLIENTS, json={"name": "Server", "redirect_uris": [REDIRECT], "auth_method": "client_secret_post"}, headers=person(web, "root")
    )
    assert made.status_code == 201 and made.headers["cache-control"] == "no-store"
    body = made.json()
    assert body["client_secret"] and "client_secret_hash" not in body
    listing = web.http.get(CLIENTS, headers=person(web, "root"))
    assert body["id"] in [c["id"] for c in listing.json()["items"]] and body["client_secret"] not in listing.text
    off = web.http.patch(f"{CLIENTS}/{body['id']}", json={"enabled": False}, headers=person(web, "root"))
    assert off.status_code == 200 and off.json()["enabled"] is False
    assert web.http.patch(f"{CLIENTS}/oc_missing", json={"enabled": False}, headers=person(web, "root")).status_code == 404
    bad = web.http.post(CLIENTS, json={"name": "Y", "redirect_uris": ["http://chat.example.test/cb"]}, headers=person(web, "root"))
    assert bad.status_code == 422


def patch_client(web, body, name="root", client_id=None):
    return web.http.patch(f"{CLIENTS}/{client_id or web.client.id}", json=body, headers=person(web, name))


def test_a_client_admin_edits_name_redirect_uris_and_scopes_over_http(web):
    new = "https://chat.example.test/connector/oauth/abc123"
    done = patch_client(web, {"name": "ChatGPT", "redirect_uris": [new], "allowed_scopes": ["architect", "mcp"]})
    assert done.status_code == 200, done.text
    body = done.json()
    assert (body["id"], body["name"], body["redirect_uris"], body["allowed_scopes"]) == (
        web.client.id, "ChatGPT", [new], ["architect", "mcp"]
    )
    assert body["token_endpoint_auth_method"] == "none" and body["enabled"] is True and "client_secret_hash" not in body
    assert patch_client(web, {"enabled": False}).json()["enabled"] is False
    after = patch_client(web, {"name": "ChatGPT 2"}).json()
    assert after["name"] == "ChatGPT 2" and after["redirect_uris"] == [new] and after["enabled"] is False
    assert patch_client(web, {"name": "x"}, name="ada").status_code == 403
    assert patch_client(web, {"name": "x"}, client_id="oc_missing").status_code == 404


@pytest.mark.parametrize("body,field", [
    ({"name": ""}, "name"),
    ({"name": "n" * 81}, "name"),
    ({"name": "  "}, "name"),
    ({"redirect_uris": []}, "redirect_uris"),
    ({"redirect_uris": [f"https://chat.example.test/{n}" for n in range(11)]}, "redirect_uris"),
    ({"redirect_uris": ["http://chat.example.test/cb"]}, "redirect_uris"),
    ({"redirect_uris": ["https://chat.example.test/cb#x"]}, "redirect_uris"),
    ({"allowed_scopes": []}, "allowed_scopes"),
    ({"allowed_scopes": ["manage"]}, "allowed_scopes"),
    ({"auth_method": "client_secret_post"}, "auth_method"),
    ({"id": "oc_other"}, "id"),
    ({"loopback_allowed": True}, "loopback_allowed"),
])
def test_a_refused_edit_names_its_field_and_changes_nothing(web, body, field):
    refused = patch_client(web, body)
    assert refused.status_code == 422, refused.text
    assert field in refused.json()["detail"][0]["loc"], refused.text
    assert web.store.get_client(web.client.id) == web.client


def test_an_edit_with_nothing_to_change_is_refused(web):
    for body in ({}, {"name": None}):
        assert patch_client(web, body).status_code == 422


def listed_client(web):
    items = web.http.get(CLIENTS, headers=person(web, "root")).json()["items"]
    return next((c for c in items if c["id"] == web.client.id), None)


def test_a_client_admin_deletes_a_client_and_the_list_counted_its_connections(web):
    assert listed_client(web)["active_connections"] == 0
    approved_redirect(web, start(web))
    assert listed_client(web)["active_connections"] == 1
    assert patch_client(web, {"name": "Chat 2"}).json()["active_connections"] == 1
    assert web.http.delete(f"{CLIENTS}/{web.client.id}", headers=person(web, "ada")).status_code == 403
    gone = web.http.delete(f"{CLIENTS}/{web.client.id}", headers=person(web, "root"))
    assert gone.status_code == 204 and gone.content == b""
    assert listed_client(web) is None
    (grant,) = web.http.get(f"{CONSENT}/grants", headers=person(web)).json()["items"]
    assert grant["revoked_at"] is not None and grant["client_name"] == "Chat 2"
    assert web.http.get(f"{OAUTH}/authorize", params=authorize_params(web), follow_redirects=False).status_code == 400
    token = web.http.post(f"{OAUTH}/token", data={"grant_type": "refresh_token", "client_id": web.client.id, "refresh_token": "x"})
    assert token.status_code == 401 and token.json()["error"] == "invalid_client"
    assert web.http.delete(f"{CLIENTS}/{web.client.id}", headers=person(web, "root")).status_code == 404
    assert patch_client(web, {"enabled": True}).status_code == 404


# ----------------------------------------------------------------------------------------- limiter and the log


def test_the_address_limiter_answers_429_before_anything_is_read(monkeypatch):
    app, tenant = build(monkeypatch, EAP_MCP_OAUTH_REQUESTS_PER_IP_PER_MINUTE="5")
    with TestClient(app, client=("10.42.0.9", 40000)) as http:
        answers = [http.post(f"{OAUTH}/token", data={"grant_type": "refresh_token"}).status_code for _ in range(8)]
        assert answers[:5] == [401] * 5 and set(answers[5:]) == {429}
        limited = http.post(f"{OAUTH}/token", data={"grant_type": "refresh_token"})
        assert limited.json() == {"error": "rate_limited"} and int(limited.headers["retry-after"]) >= 1
    app.state.database_engine.dispose()


def test_the_access_log_keeps_neither_the_redirect_nor_the_query(web, caplog):
    caplog.set_level(logging.DEBUG)
    started = start(web)
    web.http.get(f"{OAUTH}/authorize", params=authorize_params(web, code_challenge_method="plain", state="very-secret-state"), follow_redirects=False)
    approved_redirect(web, started)
    web.http.get(f"{OAUTH}/requests/{started.request_id}/status", params={"poll": started.poll})
    text_logged = caplog.text
    for needle in ("very-secret-state", "code=", "error=invalid_request", started.poll, started.cookie, started.code):
        assert needle not in text_logged
