"""Connected accounts, P1 (docs/design/connected-accounts.md, section 10), against the fake provider: OAuth clients and
apps, the connect flow with PKCE and the one-time completion ticket, who may complete it, sealed storage, disconnect
with revocation, lifecycle, audit, rate limits and what never leaves the platform. No call reaches a real provider."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import text

from eap_connected_accounts.testing import FakeProvider, ManualClock
from eap_db.testing import delete_tenant_rows
from eap_iam import Principal as IamPrincipal
from eap_iam import SignInDeclaration
from eap_iam_localadmin.provider import LocalAdminProvider
from eap_run_store.connected_accounts import ConnectedAccountStore
from eap_secrets import KEY_ENV, generate_key

from eap_api.deps import get_account_guard, get_provider_http, iam_of
from eap_api.inbound_guard import InboundGuard
from eap_api.service_deps.connected_accounts import build_account_maintenance, build_my_accounts_service
from eap_api.services.errors import Forbidden

from .conftest import get_auth_header
from .run_helpers import requires_pg

pytestmark = requires_pg
API = "/api/v1"
BASE = "https://api.example.test"
STUDIO = "https://studio.example.test/settings/connected-accounts"
CALLBACK = f"{BASE}{API}/oauth/callback"
ADDRESS = "canary.person@example.test"
SECRET = "canary-client-secret-0001"
TABLES = ("oauth_flows", "app_connections", "connected_accounts", "integration_apps", "integration_oauth_clients",
          "tenant_secrets", "audit_log")


class World:
    def __init__(self, client) -> None:
        self.client = client
        self.fake = FakeProvider(client_secret=SECRET)
        self.tenants: list[str] = []

    @property
    def engine(self):
        return self.client.app.state.database_engine

    def tenant(self) -> str:
        name = f"t{uuid.uuid4().hex[:10]}"
        self.tenants.append(name)
        return name

    def auth(self, tenant: str, user: str = "alice") -> dict[str, str]:
        return get_auth_header(tenant, user)

    def register_client(self, tenant: str, **body) -> dict:
        auth = self.auth(tenant, "admin")
        put = self.client.put(f"{API}/secrets/google-client", json={"value": SECRET}, headers=auth)
        assert put.status_code == 200, put.text
        body = {"client_id": self.fake.client_id, "client_secret_ref": "secret:google-client", **body}
        response = self.client.put(f"{API}/oauth-clients/google", json=body, headers=auth)
        assert response.status_code == 200, response.text
        return response.json()

    def add_app(self, tenant: str, directory_id: str = "gmail", **body) -> dict:
        response = self.client.post(
            f"{API}/apps", json={"directory_id": directory_id, **body}, headers=self.auth(tenant, "admin")
        )
        assert response.status_code == 201, response.text
        return response.json()

    def configured(self, *apps: str) -> str:
        tenant = self.tenant()
        self.register_client(tenant)
        for app in apps or ("gmail",):
            self.add_app(tenant, app)
        return tenant

    def start(self, tenant: str, user: str = "alice", app: str = "gmail", **body):
        body = {"return_to": "studio", **body}
        return self.client.post(f"{API}/me/apps/{app}/connect", json=body, headers=self.auth(tenant, user))

    def callback(self, **params):
        return self.client.get(f"{API}/oauth/callback", params=params, follow_redirects=False)

    def consent(self, started, **who) -> dict[str, str]:
        """The person agrees at the provider and the browser follows the redirect: `{flow, ticket}`."""
        assert started.status_code == 200, started.text
        url = started.json()["authorization_url"]
        state = parse_qs(urlsplit(url).query)["state"][0]
        code = self.fake.consent(url, **who)
        back = self.callback(code=code, state=state)
        assert back.status_code == 303, back.text
        location = urlsplit(back.headers["location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == STUDIO
        assert back.headers["cache-control"] == "no-store" and back.headers["referrer-policy"] == "no-referrer"
        assert code not in back.headers["location"]
        return {k: v[0] for k, v in parse_qs(location.fragment).items()}

    def complete(self, tenant: str, landed: dict[str, str], user: str = "alice"):
        return self.client.post(
            f"{API}/me/connect-flows/{landed['flow']}", json={"ticket": landed["ticket"]},
            headers=self.auth(tenant, user),
        )

    def connect(self, tenant: str, user: str = "alice", app: str = "gmail", **who) -> dict:
        who = {"sub": f"sub-{user}", "email": ADDRESS, **who}
        done = self.complete(tenant, self.consent(self.start(tenant, user, app), **who), user)
        assert done.status_code == 200, done.text
        return done.json()

    def mine(self, tenant: str, user: str = "alice") -> list[dict]:
        response = self.client.get(f"{API}/me/connections", headers=self.auth(tenant, user))
        assert response.status_code == 200, response.text
        return response.json()["items"]

    def audit(self, tenant: str) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT * FROM audit_log WHERE tenant_id = :t ORDER BY at, id"), {"t": tenant}
            ).mappings().all()
        return [dict(r) for r in rows]

    def become(self, tenant: str, user: str, subject: str) -> None:
        """Rows as another identity provider's sign-in would have left them (a dev bearer's subject has no prefix)."""
        with self.engine.begin() as conn:
            account = conn.execute(text(
                "SELECT id, provider, provider_account_id FROM connected_accounts WHERE tenant_id = :t AND subject = :u"
            ), {"t": tenant, "u": user}).one()
            links = conn.execute(text(
                "DELETE FROM app_connections WHERE tenant_id = :t AND subject = :u RETURNING app_id, account_id, is_default"
            ), {"t": tenant, "u": user}).all()
            conn.execute(text("UPDATE connected_accounts SET subject = :s WHERE tenant_id = :t AND id = :a"),
                         {"s": subject, "t": tenant, "a": account.id})
            # The sealed values are bound to the row, not the subject, so they still open.
            for link in links:
                conn.execute(text(
                    "INSERT INTO app_connections (tenant_id, subject, app_id, account_id, is_default)"
                    " VALUES (:t, :s, :app, :a, :d)"
                ), {"t": tenant, "s": subject, "app": link.app_id, "a": link.account_id, "d": link.is_default})

    def refresh_tokens(self) -> list[str]:
        return [v for v in self.fake.issued if v.startswith("fake-refresh")]

    def status(self, tenant: str, account_id: str) -> str:
        with self.engine.connect() as conn:
            return conn.execute(
                text("SELECT status FROM connected_accounts WHERE tenant_id = :t AND id = :a"),
                {"t": tenant, "a": account_id},
            ).scalar_one()


@pytest.fixture
def world(client, monkeypatch):
    monkeypatch.setenv(KEY_ENV, generate_key())
    monkeypatch.setenv("EAP_EXTERNAL_BASE_URL", BASE)
    monkeypatch.setenv("EAP_ACCOUNT_RETURN_URLS", f"studio={STUDIO}")
    w = World(client)
    client.app.dependency_overrides[get_provider_http] = lambda: w.fake.http_client
    yield w
    client.app.dependency_overrides.pop(get_provider_http, None)
    with w.engine.begin() as conn:
        for tenant in w.tenants:
            delete_tenant_rows(conn, tenant, *TABLES)


# -- off until configured ------------------------------------------------------------------------------------------


def test_nobody_can_connect_until_an_admin_registers_a_client(world):
    tenant = world.tenant()
    world.add_app(tenant)
    listed = world.client.get(f"{API}/apps", headers=world.auth(tenant)).json()["items"]
    assert [(a["slug"], a["configured"]) for a in listed] == [("gmail", False)]
    refused = world.start(tenant)
    assert (refused.status_code, refused.json()["code"]) == (409, "oauth_client_missing")
    world.register_client(tenant)
    assert world.client.get(f"{API}/apps/gmail", headers=world.auth(tenant)).json()["configured"] is True
    assert world.start(tenant).status_code == 200


@pytest.mark.parametrize(("variable", "code"), [
    ("EAP_EXTERNAL_BASE_URL", "external_base_url_unset"),
    ("EAP_ACCOUNT_RETURN_URLS", "return_target_unknown"),
])
def test_connecting_needs_the_public_address_and_a_known_return_name(world, monkeypatch, variable, code):
    tenant = world.configured()
    monkeypatch.delenv(variable)
    assert world.start(tenant).json()["code"] == code


def test_a_return_address_is_never_taken_from_the_caller(world):
    tenant = world.configured()
    refused = world.start(tenant, return_to="https://elsewhere.example.test/")
    assert (refused.status_code, refused.json()["code"]) == (422, "return_target_unknown")


@pytest.mark.parametrize("value", [
    "studio", "studio=http://studio.example.test/", "studio=https://user:pw@studio.example.test/",
    "Studio Pages=https://studio.example.test/", "studio=https://studio.example.test/#frag",
])
def test_a_malformed_return_setting_refuses_to_start(monkeypatch, value):
    from eap_api.account_settings import AccountSettingsError, return_urls

    monkeypatch.setenv("EAP_ACCOUNT_RETURN_URLS", value)
    with pytest.raises(AccountSettingsError):
        return_urls()


# -- clients and apps -----------------------------------------------------------------------------------------------


def test_the_admin_page_reads_the_redirect_address_and_never_a_secret(world):
    tenant = world.tenant()
    before = world.client.get(f"{API}/oauth-clients", headers=world.auth(tenant)).json()["items"]
    assert [(p["provider"], p["redirect_uri"], p["client"]) for p in before] == [("google", CALLBACK, None)]
    assert "gmail.send" not in [c["id"] for c in before[0]["capabilities"]]
    saved = world.register_client(tenant)
    assert saved["client_secret_ref"] == "secret:google-client" and SECRET not in str(saved)


@pytest.mark.parametrize(("body", "code"), [
    ({"client_id": "c", "client_secret_ref": "canary-pasted-secret"}, "secret_ref_required"),
    ({"client_id": "c", "client_secret_ref": "secret:not-there"}, "secret_not_found"),
    ({"client_id": "", "client_secret_ref": "secret:google-client"}, "invalid_request"),
    ({"client_id": "c", "client_secret_ref": "secret:google-client", "capabilities": ["gmail.send"]},
     "capability_unavailable"),
])
def test_a_client_is_refused_without_echoing_what_was_typed(world, body, code):
    tenant = world.tenant()
    auth = world.auth(tenant, "admin")
    world.client.put(f"{API}/secrets/google-client", json={"value": SECRET}, headers=auth)
    refused = world.client.put(f"{API}/oauth-clients/google", json=body, headers=auth)
    assert (refused.status_code, refused.json()["code"]) == (422, code)
    assert "canary-pasted-secret" not in refused.text
    unknown = world.client.put(f"{API}/oauth-clients/nobody", json=body, headers=auth)
    assert unknown.status_code == 404


def test_the_client_secret_cannot_be_deleted_or_used_elsewhere(world):
    tenant = world.configured()
    auth = world.auth(tenant, "admin")
    refused = world.client.delete(f"{API}/secrets/google-client", headers=auth)
    assert (refused.status_code, refused.json()["code"]) == (409, "secret_in_use")
    connection = world.client.post(f"{API}/settings/connections", headers=auth, json={
        "name": "c", "kind": "api_token", "config": {"provider": "github"},
        "credential_refs": {"token": "secret:google-client"},
    })
    assert (connection.status_code, connection.json()["code"]) == (422, "secret_reserved")


def test_a_new_client_id_asks_for_confirmation(world):
    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]
    auth = world.auth(tenant, "admin")
    body = {"client_id": "client-2", "client_secret_ref": "secret:google-client"}
    refused = world.client.put(f"{API}/oauth-clients/google", json=body, headers=auth)
    assert (refused.status_code, refused.json()["code"]) == (409, "client_change_confirm_required")
    assert world.status(tenant, account) == "active"
    assert world.client.put(
        f"{API}/oauth-clients/google", json={**body, "confirm_new_client": True}, headers=auth
    ).status_code == 200
    assert world.mine(tenant)[0]["accounts"][0]["status"] == "needs_reauth"


def test_apps_come_from_the_vetted_directory(world):
    tenant = world.tenant()
    auth = world.auth(tenant, "admin")
    directory = world.client.get(f"{API}/app-directory", headers=auth).json()["items"]
    assert {d["id"] for d in directory} == {"gmail", "google-calendar", "google-drive"}
    unknown = world.client.post(f"{API}/apps", json={"directory_id": "mine"}, headers=auth)
    assert (unknown.status_code, unknown.json()["code"]) == (422, "directory_entry_unknown")
    wider = world.client.post(
        f"{API}/apps", json={"directory_id": "gmail", "capabilities": ["drive.read"]}, headers=auth
    )
    assert (wider.status_code, wider.json()["code"]) == (422, "capability_unavailable")
    bad = world.client.post(f"{API}/apps", json={"directory_id": "gmail", "slug": "Bad Slug"}, headers=auth)
    assert bad.status_code == 422
    made = world.add_app(tenant, capabilities=["gmail.read"], bot_access="any_owner")
    assert (made["slug"], made["bot_access"], made["revision"]) == ("gmail", "any_owner", 1)
    again = world.client.post(f"{API}/apps", json={"directory_id": "gmail"}, headers=auth)
    assert (again.status_code, again.json()["code"]) == (409, "app_slug_conflict")


def test_only_an_admin_changes_clients_and_apps_and_reads_stay_open(world, client):
    tenant = world.configured()
    iam = iam_of(client.app)

    class Reader:
        name = "reader"

        def __getattr__(self, item):
            return getattr(iam.policy, item)

        async def check(self, principal, action, resource):
            from eap_iam import Decision

            return Decision(allowed=action == "read", reason="test")

    client.app.state.iam = dataclasses.replace(iam, policy=Reader())
    try:
        auth = world.auth(tenant, "bob")
        assert client.get(f"{API}/apps", headers=auth).status_code == 200
        for response in (
            client.post(f"{API}/apps", json={"directory_id": "google-drive"}, headers=auth),
            client.patch(f"{API}/apps/gmail", json={"enabled": False}, headers=auth),
            client.delete(f"{API}/apps/gmail", headers=auth),
            client.get(f"{API}/oauth-clients", headers=auth),
            client.put(f"{API}/oauth-clients/google",
                       json={"client_id": "x", "client_secret_ref": "secret:google-client"}, headers=auth),
        ):
            assert response.status_code == 403, response.text
        assert world.start(tenant, "bob").status_code == 200  # connecting your own account is no admin right
    finally:
        client.app.state.iam = iam


# -- the connect flow -----------------------------------------------------------------------------------------------


def test_a_person_connects_and_sees_their_account(world):
    tenant = world.configured()
    started = world.start(tenant)
    query = {k: v[0] for k, v in parse_qs(urlsplit(started.json()["authorization_url"]).query).items()}
    assert query["redirect_uri"] == CALLBACK and query["code_challenge_method"] == "S256"
    assert "gmail.compose" in query["scope"] and "gmail.send" not in query["scope"]
    done = world.complete(tenant, world.consent(started, sub="sub-1", email=ADDRESS)).json()
    assert done["app"] == "gmail" and done["account"]["address"] == ADDRESS
    assert done["account"]["capabilities"] == ["gmail.read", "gmail.draft"] and done["account"]["is_default"]
    [item] = world.mine(tenant)
    assert item["app"] == "gmail" and [a["status"] for a in item["accounts"]] == ["active"]
    assert world.fake.exchanges == 1


def test_an_unticked_scope_shows_as_not_granted(world):
    tenant = world.configured()
    asked = parse_qs(urlsplit(world.start(tenant).json()["authorization_url"]).query)["scope"][0].split()
    granted = [s for s in asked if not s.endswith("gmail.compose")]
    account = world.connect(tenant, granted=granted)["account"]
    assert account["capabilities"] == ["gmail.read"]


def test_the_state_and_the_ticket_work_once(world):
    tenant = world.configured()
    started = world.start(tenant)
    url = started.json()["authorization_url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    landed = world.consent(started)
    replay = world.callback(code=world.fake.consent(url), state=state)
    assert replay.status_code == 400 and "location" not in replay.headers
    assert world.callback(code="c", state="never-issued").text == replay.text  # one answer for all of them
    assert world.callback().text == replay.text
    assert world.complete(tenant, landed).status_code == 200
    again = world.complete(tenant, landed)
    assert (again.status_code, again.json()["code"]) == (409, "flow_not_open")
    assert world.fake.exchanges == 1


def test_a_wrong_ticket_burns_the_one_attempt(world):
    tenant = world.configured()
    landed = world.consent(world.start(tenant))
    wrong = world.complete(tenant, {**landed, "ticket": "wrong-ticket"})
    assert (wrong.status_code, wrong.json()["code"]) == (422, "flow_ticket_invalid")
    assert world.complete(tenant, landed).status_code == 409
    assert world.fake.exchanges == 0 and world.mine(tenant) == []


def test_an_expired_flow_connects_nothing(world):
    tenant = world.configured()
    started = world.start(tenant)
    with world.engine.begin() as conn:
        conn.execute(text("UPDATE oauth_flows SET expires_at = now() - interval '1 second' WHERE tenant_id = :t"),
                     {"t": tenant})
    url = started.json()["authorization_url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    assert world.callback(code=world.fake.consent(url), state=state).status_code == 400
    landed = world.consent(world.start(tenant))
    with world.engine.begin() as conn:
        conn.execute(text("UPDATE oauth_flows SET expires_at = now() - interval '1 second' WHERE tenant_id = :t"),
                     {"t": tenant})
    assert world.complete(tenant, landed).json()["code"] == "flow_not_open"
    assert world.mine(tenant) == []


@pytest.mark.parametrize("who", ["another person", "another tenant"])
def test_somebody_else_holding_the_ticket_cannot_complete_it_and_ends_it(world, who):
    tenant, other = world.configured(), world.configured()
    landed = world.consent(world.start(tenant))
    where, user = (tenant, "mallory") if who == "another person" else (other, "alice")
    refused = world.complete(where, landed, user=user)
    assert (refused.status_code, refused.json()["code"]) == (404, "flow_not_found")
    # The ticket reached somebody who did not start this: nobody can complete it now.
    assert world.complete(tenant, landed).json()["code"] == "flow_not_open"
    assert world.fake.exchanges == 0 and world.mine(tenant) == []


def test_somebody_else_without_the_ticket_ends_nothing(world):
    tenant = world.configured()
    landed = world.consent(world.start(tenant))
    guess = {**landed, "ticket": "not-the-ticket"}
    assert world.complete(tenant, guess, user="mallory").status_code == 404
    assert world.complete(tenant, landed).status_code == 200


def test_an_attacker_who_sends_the_link_to_a_victim_connects_nothing(world):
    """The attacker starts, the victim consents in their own browser: the ticket reaches the victim alone, and the
    victim did not start the flow."""
    tenant = world.configured()
    started = world.start(tenant, user="attacker")
    landed_with_victim = world.consent(started, sub="victim-account", email="victim@example.test")
    assert world.complete(tenant, landed_with_victim, user="victim").status_code == 404
    guessed = world.complete(
        tenant, {"flow": started.json()["flow_id"], "ticket": "attacker-has-no-ticket"}, user="attacker"
    )
    assert guessed.json()["code"] == "flow_not_open"  # the victim's attempt ended it
    assert world.fake.exchanges == 0
    assert world.mine(tenant, "attacker") == [] and world.mine(tenant, "victim") == []


def test_a_person_who_says_no_comes_back_with_a_failed_status(world):
    tenant = world.configured()
    url = world.start(tenant).json()["authorization_url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    back = world.callback(error="access_denied", state=state)
    assert back.status_code == 303 and back.headers["location"] == f"{STUDIO}?status=failed"
    assert world.callback(code=world.fake.consent(url), state=state).status_code == 400


def test_a_second_app_adds_scopes_to_the_same_account(world):
    tenant = world.configured("gmail", "google-drive")
    first = world.connect(tenant)["account"]
    started = world.start(tenant, app="google-drive")
    query = {k: v[0] for k, v in parse_qs(urlsplit(started.json()["authorization_url"]).query).items()}
    assert query["include_granted_scopes"] == "true" and query["login_hint"] == ADDRESS
    assert "gmail.readonly" in query["scope"] and "drive.readonly" in query["scope"]
    done = world.complete(tenant, world.consent(started, sub="sub-alice", email=ADDRESS)).json()
    assert done["account"]["id"] == first["id"]
    assert sorted(i["app"] for i in world.mine(tenant)) == ["gmail", "google-drive"]


def test_signing_in_as_somebody_else_is_refused_unless_another_account_was_asked(world):
    tenant = world.configured()
    first = world.connect(tenant)["account"]
    landed = world.consent(world.start(tenant), sub="somebody-else", email="else@example.test")
    refused = world.complete(tenant, landed)
    assert (refused.status_code, refused.json()["code"]) == (409, "account_mismatch")
    assert "else@example.test" not in refused.text
    started = world.start(tenant, another_account=True)
    assert "login_hint" not in started.json()["authorization_url"]
    second = world.complete(tenant, world.consent(started, sub="somebody-else", email="else@example.test")).json()
    assert second["account"]["id"] != first["id"] and second["account"]["is_default"] is False
    [item] = world.mine(tenant)
    assert len(item["accounts"]) == 2
    chosen = world.client.post(
        f"{API}/me/apps/gmail/accounts/{second['account']['id']}/default", headers=world.auth(tenant)
    )
    assert chosen.status_code == 204
    assert [a["id"] for a in world.mine(tenant)[0]["accounts"] if a["is_default"]] == [second["account"]["id"]]


def test_the_provider_failing_at_completion_connects_nothing(world):
    tenant = world.configured()
    landed = world.consent(world.start(tenant))
    world.fake.fail = "server_error"
    failed = world.complete(tenant, landed)
    assert (failed.status_code, failed.json()["code"]) == (503, "provider_unavailable")
    assert world.mine(tenant) == []


def test_a_disabled_app_refuses_and_keeps_the_connection(world):
    tenant = world.configured()
    world.connect(tenant)
    auth = world.auth(tenant, "admin")
    landed = world.consent(world.start(tenant))
    assert world.client.patch(f"{API}/apps/gmail", json={"enabled": False}, headers=auth).status_code == 200
    assert world.start(tenant).json()["code"] == "app_disabled"
    assert world.complete(tenant, landed).json()["code"] == "app_disabled"
    assert len(world.mine(tenant)) == 1


# -- whose accounts -------------------------------------------------------------------------------------------------


def test_nobody_reaches_another_persons_account_an_admin_included(world):
    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]
    other = world.configured()
    for who, where in (("bob", tenant), ("admin", tenant), ("alice", other)):
        auth = world.auth(where, who)
        for path in (f"{API}/me/accounts/{account}/check", f"{API}/me/accounts/{account}/disconnect",
                     f"{API}/me/apps/gmail/accounts/{account}/default"):
            assert world.client.post(path, headers=auth).status_code == 404, (who, path)
        assert world.mine(where, who) == []
    assert world.status(tenant, account) == "active"


def test_an_admin_sees_app_status_and_dates_only_and_may_disconnect(world):
    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]
    auth = world.auth(tenant, "admin")
    seen = world.client.get(f"{API}/iam/members/alice/connections", headers=auth)
    assert seen.status_code == 200 and ADDRESS not in seen.text and account not in seen.text
    [row] = seen.json()["items"]
    assert set(row) == {"app", "status", "connected_at", "last_used_at"} and row["app"] == "gmail"
    assert world.client.delete(f"{API}/iam/members/alice/connections", headers=auth).status_code == 204
    assert world.status(tenant, account) == "revoked" and world.mine(tenant) == []


@pytest.mark.parametrize(("kind", "provider"), [
    ("api_key", "apikey"), ("run", "apikey"), ("webhook", "webhook"), ("user", "cf-access"), ("service", "zitadel"),
])
def test_only_a_persons_own_sign_in_may_connect(world, client, kind, provider):
    tenant = world.configured()
    service = build_my_accounts_service(client.app, IamPrincipal(
        tenant_id=tenant, kind=kind, subject="x@example.test" if provider == "cf-access" else "x", provider=provider,
        # Even a principal that says it may: the kind must be a person too.
        sign_in=SignInDeclaration(connected_accounts=provider == "zitadel"),
    ))
    with pytest.raises(Forbidden) as caught:
        service.connections()
    assert caught.value.code == "not_a_person"


def test_an_api_key_is_refused_on_the_routes(world):
    tenant = world.configured()
    made = world.client.post(
        f"{API}/api-keys", json={"name": "k", "scopes": ["manage"]}, headers=world.auth(tenant, "admin")
    )
    assert made.status_code == 201, made.text
    auth = {"Authorization": f"Bearer {made.json()['key']}"}
    for response in (
        world.client.get(f"{API}/me/connections", headers=auth),
        world.client.post(f"{API}/me/apps/gmail/connect", json={"return_to": "studio"}, headers=auth),
        world.client.post(f"{API}/me/connect-flows/x", json={"ticket": "t"}, headers=auth),
        world.client.post(f"{API}/apps", json={"directory_id": "google-drive"}, headers=auth),
    ):
        assert response.status_code == 401, response.text


# -- disconnect and lifecycle ---------------------------------------------------------------------------------------


def test_disconnecting_an_account_revokes_it_and_deletes_the_credential(world):
    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]
    gone = world.client.post(f"{API}/me/accounts/{account}/disconnect", headers=world.auth(tenant))
    assert gone.json() == {"disconnected": True, "revocation_pending": False, "also_ended": []}
    refresh = [v for v in world.fake.issued if v.startswith("fake-refresh")]
    assert all(world.fake.revoked(v) for v in refresh)
    assert world.mine(tenant) == [] and world.status(tenant, account) == "revoked"
    with world.engine.connect() as conn:
        assert conn.execute(text(
            "SELECT count(*) FROM connected_accounts WHERE tenant_id = :t AND credential_sealed IS NOT NULL"
        ), {"t": tenant}).scalar_one() == 0


def test_disconnecting_an_app_names_the_apps_that_end_with_it_and_waits_for_the_word(world):
    tenant = world.configured("gmail", "google-drive")
    world.connect(tenant)
    world.connect(tenant, app="google-drive")
    auth = world.auth(tenant)
    preview = world.client.get(f"{API}/me/apps/gmail/disconnect-preview", headers=auth).json()
    assert preview == {"accounts": 1, "also_ends": ["google-drive"]}
    unconfirmed = world.client.post(f"{API}/me/apps/gmail/disconnect", json={}, headers=auth)
    assert (unconfirmed.status_code, unconfirmed.json()["code"]) == (409, "disconnect_confirm_required")
    assert unconfirmed.json()["errors"] == ["google-drive"] and len(world.mine(tenant)) == 2
    done = world.client.post(f"{API}/me/apps/gmail/disconnect", json={"also_ends": ["google-drive"]}, headers=auth)
    assert done.json() == {"disconnected": True, "revocation_pending": False, "also_ended": ["google-drive"]}
    assert world.mine(tenant) == []
    repeat = world.client.post(f"{API}/me/apps/gmail/disconnect", json={}, headers=auth)
    assert repeat.json() == {"disconnected": False, "revocation_pending": False, "also_ended": []}


def test_a_revocation_the_provider_did_not_take_is_retried(world, client):
    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]
    world.fake.fail = "server_error"
    pending = world.client.post(f"{API}/me/accounts/{account}/disconnect", headers=world.auth(tenant)).json()
    assert pending["revocation_pending"] is True
    assert world.status(tenant, account) == "revoking" and world.mine(tenant) == []
    world.fake.fail = None
    maintenance = build_account_maintenance(client.app, http=world.fake.http_client)
    asyncio.run(maintenance.retry_revocations())
    assert world.status(tenant, account) == "revoked"


def test_removing_an_app_disconnects_the_accounts_nothing_else_uses(world):
    tenant = world.configured("gmail", "google-drive")
    shared = world.connect(tenant)["account"]["id"]
    world.connect(tenant, app="google-drive")
    alone = world.connect(tenant, user="bob")["account"]["id"]
    auth = world.auth(tenant, "admin")
    assert world.client.delete(f"{API}/apps/gmail", headers=auth).status_code == 204
    assert (world.status(tenant, shared), world.status(tenant, alone)) == ("active", "revoked")
    assert world.client.get(f"{API}/apps/gmail", headers=auth).status_code == 404


def test_check_finds_a_dead_token_marks_it_and_reconnect_heals_it(world):
    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]
    auth = world.auth(tenant)
    assert world.client.post(f"{API}/me/accounts/{account}/check", headers=auth).json() == {
        "status": "active", "error_code": None,
    }
    world.fake.revoke_all()
    checked = world.client.post(f"{API}/me/accounts/{account}/check", headers=auth).json()
    assert checked == {"status": "needs_reauth", "error_code": "account_needs_reauth"}
    assert world.mine(tenant)[0]["accounts"][0]["status"] == "needs_reauth"
    assert "connected_account.needs_reauth" in [r["action"] for r in world.audit(tenant)]
    assert world.connect(tenant)["account"]["id"] == account
    assert world.mine(tenant)[0]["accounts"][0]["status"] == "active"


def test_a_removed_member_is_disconnected_at_once(world, client):
    from eap_iam import Member

    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]

    class Source:
        name = "fake"
        mutable = True

        async def list_members(self, tenant_id):
            return [Member(id="admin", roles=("admin",)), Member(id="alice", roles=("editor",))]

        async def remove(self, tenant_id, member_id):
            return None

        async def roles_of(self, tenant_id, subject):
            return frozenset({"admin"})

    iam = iam_of(client.app)
    client.app.state.iam = dataclasses.replace(iam, membership=Source())
    try:
        removed = client.delete(f"{API}/iam/members/alice", headers=world.auth(tenant, "admin"))
        assert removed.status_code == 204, removed.text
    finally:
        client.app.state.iam = iam
    assert world.status(tenant, account) == "revoked"


def test_the_sweep_disconnects_only_after_a_day_of_a_definite_no(world, client):
    tenant = world.configured()
    accounts = {}
    for user in ("gone", "stays", "unknown"):
        accounts[user] = world.connect(tenant, user=user)["account"]["id"]
        world.become(tenant, user, f"zitadel:{user}")

    class Source:
        name = "zitadel"
        mutable = False
        answers = {"zitadel:gone": frozenset(), "zitadel:stays": frozenset({"viewer"})}

        async def roles_of(self, tenant_id, subject):
            if tenant_id != tenant:
                return frozenset({"viewer"})
            if subject not in self.answers:
                raise RuntimeError("the identity provider is away")
            return self.answers[subject]

    clock = ManualClock()
    source = Source()
    maintenance = build_account_maintenance(client.app, http=world.fake.http_client, membership=source, clock=clock)
    asyncio.run(maintenance.sweep_memberships())
    clock.advance(timedelta(hours=23))
    asyncio.run(maintenance.sweep_memberships())
    assert world.status(tenant, accounts["gone"]) == "active"
    source.answers["zitadel:gone"] = frozenset({"viewer"})  # back again: the day starts over
    asyncio.run(maintenance.sweep_memberships())
    source.answers["zitadel:gone"] = frozenset()
    asyncio.run(maintenance.sweep_memberships())
    clock.advance(timedelta(hours=25))
    asyncio.run(maintenance.sweep_memberships())
    assert world.status(tenant, accounts["gone"]) == "revoked"
    assert (world.status(tenant, accounts["stays"]), world.status(tenant, accounts["unknown"])) == ("active", "active")


@pytest.mark.parametrize(("source_name", "foreign"), [
    ("zitadel", ("localadmin:admin", "alice")),
    ("localadmin", ("zitadel:123", "alice")),
])
def test_the_sweep_never_judges_a_person_of_another_sign_in(world, client, source_name, foreign):
    """A membership source knows its own subjects only: for any other, "no roles" says nothing."""
    tenant = world.configured()
    accounts = []
    for index, subject in enumerate((*foreign, f"{source_name}:left")):
        accounts.append(world.connect(tenant, user=f"u{index}")["account"]["id"])
        world.become(tenant, f"u{index}", subject)
    asked: list[str] = []

    class Source:
        name = source_name
        mutable = False

        async def roles_of(self, tenant_id, subject):
            if tenant_id != tenant:
                return frozenset({"viewer"})
            asked.append(subject)
            return frozenset()

    clock = ManualClock()
    maintenance = build_account_maintenance(client.app, http=world.fake.http_client, membership=Source(), clock=clock)
    asyncio.run(maintenance.sweep_memberships())
    clock.advance(timedelta(hours=25))
    asyncio.run(maintenance.sweep_memberships())
    assert set(asked) == {f"{source_name}:left"}
    assert [world.status(tenant, a) for a in accounts] == ["active", "active", "revoked"]


@pytest.fixture
def built_in_admin_configured(client):
    """The running chain also has the built-in admin's sign-in: its declaration says where a bare member id is looked up."""
    iam = iam_of(client.app)
    client.app.state.iam = dataclasses.replace(iam, providers=(*iam.providers, LocalAdminProvider.__new__(LocalAdminProvider)))
    yield
    client.app.state.iam = iam


@pytest.mark.parametrize("member", ["ops", "localadmin:ops"])
def test_an_admin_disconnects_the_built_in_admin(world, built_in_admin_configured, member):
    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]
    world.become(tenant, "alice", "localadmin:ops")
    auth = world.auth(tenant, "admin")
    [row] = world.client.get(f"{API}/iam/members/{member}/connections", headers=auth).json()["items"]
    assert row["app"] == "gmail"
    assert world.client.delete(f"{API}/iam/members/{member}/connections", headers=auth).status_code == 204
    assert world.status(tenant, account) == "revoked"


def test_flows_are_pruned_after_a_day(world, client):
    tenant = world.configured()
    world.start(tenant)
    clock = ManualClock()
    maintenance = build_account_maintenance(client.app, http=world.fake.http_client, clock=clock)
    count = lambda: world.engine.connect().execute(  # noqa: E731
        text("SELECT count(*) FROM oauth_flows WHERE tenant_id = :t"), {"t": tenant}).scalar_one()
    asyncio.run(maintenance.prune_flows())
    assert count() == 1
    clock.advance(timedelta(hours=25))
    asyncio.run(maintenance.prune_flows())
    assert count() == 0


# -- grants the platform must not leave behind ----------------------------------------------------------------------


def test_a_sign_in_without_lasting_access_leaves_no_grant(world):
    tenant = world.configured()
    landed = world.consent(world.start(tenant))
    world.fake.no_refresh_token = True
    refused = world.complete(tenant, landed)
    assert (refused.status_code, refused.json()["code"]) == (409, "no_refresh_token")
    access = [v for v in world.fake.issued if v.startswith("fake-access")]
    assert access and all(world.fake.revoked(v) for v in access)


def test_a_mismatched_account_is_revoked(world):
    tenant = world.configured()
    world.connect(tenant)
    kept = world.refresh_tokens()
    landed = world.consent(world.start(tenant), sub="somebody-else")
    assert world.complete(tenant, landed).json()["code"] == "account_mismatch"
    [obtained] = [v for v in world.refresh_tokens() if v not in kept]
    assert world.fake.revoked(obtained) and not any(world.fake.revoked(v) for v in kept)


def test_a_mismatched_account_that_is_already_connected_is_not_revoked(world):
    """A provider's revocation is account wide: it would end the connection the person already has."""
    tenant = world.configured()
    world.connect(tenant, sub="work")
    second = world.consent(world.start(tenant, another_account=True), sub="private")
    assert world.complete(tenant, second).status_code == 200
    # The default is `work`; signing in as `private` without asking for another account is a mismatch.
    landed = world.consent(world.start(tenant), sub="private")
    assert world.complete(tenant, landed).json()["code"] == "account_mismatch"
    assert not any(world.fake.revoked(v) for v in world.refresh_tokens())
    assert [a["status"] for a in world.mine(tenant)[0]["accounts"]] == ["active", "active"]


def test_reconnecting_waits_while_the_account_is_still_being_disconnected(world, client):
    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]
    [old] = world.refresh_tokens()
    world.fake.fail = "server_error"
    world.client.post(f"{API}/me/accounts/{account}/disconnect", headers=world.auth(tenant))
    world.fake.fail = None
    refused = world.complete(tenant, world.consent(world.start(tenant), sub="sub-alice"))
    assert (refused.status_code, refused.json()["code"]) == (409, "account_disconnecting")
    assert world.status(tenant, account) == "revoking"
    [fresh] = [v for v in world.refresh_tokens() if v != old]
    assert world.fake.revoked(fresh)
    maintenance = build_account_maintenance(client.app, http=world.fake.http_client)
    asyncio.run(maintenance.retry_revocations())
    assert world.fake.revoked(old) and world.status(tenant, account) == "revoked"
    assert world.connect(tenant)["account"]["id"] == account


def test_an_app_removed_while_the_sign_in_completes_leaves_nothing_behind(world, monkeypatch):
    tenant = world.configured()
    landed = world.consent(world.start(tenant))
    save = ConnectedAccountStore.save_account

    def removed_meanwhile(store, tenant_id, *args, **kwargs):
        store.delete_app(tenant_id, "gmail")
        return save(store, tenant_id, *args, **kwargs)

    monkeypatch.setattr(ConnectedAccountStore, "save_account", removed_meanwhile)
    refused = world.complete(tenant, landed)
    assert (refused.status_code, refused.json()["code"]) == (404, "app_not_found")
    with world.engine.connect() as conn:
        assert conn.execute(
            text("SELECT count(*) FROM connected_accounts WHERE tenant_id = :t"), {"t": tenant}
        ).scalar_one() == 0
    assert all(world.fake.revoked(v) for v in world.refresh_tokens())


def test_a_webhook_trigger_cannot_sign_with_the_client_secret(world):
    tenant = world.configured()
    headers = world.auth(tenant, "admin")
    spec = {
        "name": "Push", "start": "now", "steps": [{"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}],
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    }
    made = world.client.post(f"{API}/workflows", json={"spec": spec}, headers=headers)
    assert made.status_code == 201, made.text
    workflow = made.json()["id"]
    assert world.client.post(f"{API}/workflows/{workflow}/versions", headers=headers).status_code == 201
    refused = world.client.post(f"{API}/webhook-triggers", headers=headers, json={
        "name": "push", "workflow_id": workflow, "version": "latest", "preset": "github",
        "secrets": ["secret:google-client"],
        "actions": {"start": {"payload_schema": {"type": "object"}, "input_map": {}}},
    })
    assert (refused.status_code, refused.json()["code"]) == (422, "secret_reserved"), refused.text
    with world.engine.begin() as conn:
        delete_tenant_rows(conn, tenant, "workflow_versions", "workflows")


# -- audit, limits and what never leaves ----------------------------------------------------------------------------


def test_audit_names_rows_and_capabilities(world):
    tenant = world.configured()
    account = world.connect(tenant)["account"]["id"]
    world.client.post(f"{API}/me/accounts/{account}/disconnect", headers=world.auth(tenant))
    rows = {r["action"]: r for r in world.audit(tenant)}
    assert {"oauth_client.put", "integration_app.create", "connected_account.connect",
            "connected_account.disconnect"} <= set(rows)
    connected = rows["connected_account.connect"]
    assert connected["resource_id"] == account and connected["actor_subject"] == "alice"
    assert connected["detail"] == {"app": "gmail", "provider": "google", "capabilities": "gmail.read gmail.draft"}


def test_no_token_code_ticket_secret_or_address_leaves_by_logs_audit_or_errors(world, caplog):
    caplog.set_level(logging.DEBUG)
    tenant = world.configured()
    started = world.start(tenant)
    landed = world.consent(started, sub="canary-provider-account", email=ADDRESS)
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    replay = world.callback(code="canary-authorization-code", state=state)
    spare = world.consent(world.start(tenant))
    wrong = world.complete(tenant, spare, user="mallory")
    done = world.complete(tenant, landed).json()
    account = done["account"]["id"]
    auth = world.auth(tenant)
    checked = world.client.post(f"{API}/me/accounts/{account}/check", headers=auth)
    world.fake.fail = "server_error"
    outage = world.client.post(f"{API}/me/accounts/{account}/check", headers=auth)
    world.fake.fail = None
    world.fake.revoke_all()
    dead = world.client.post(f"{API}/me/accounts/{account}/check", headers=auth)
    gone = world.client.post(f"{API}/me/accounts/{account}/disconnect", headers=auth)

    canaries = [*world.fake.issued, SECRET, landed["ticket"], spare["ticket"], state, ADDRESS, "canary-provider-account",
                "canary-authorization-code"]
    assert len(world.fake.issued) >= 3
    logged = "\n".join(f"{r.getMessage()} {r.exc_text or ''} {r.__dict__}" for r in caplog.records)
    audit = str(world.audit(tenant))
    errors = " ".join(r.text for r in (replay, wrong, checked, outage, dead, gone))
    with world.engine.connect() as conn:
        events = str(conn.execute(text("SELECT * FROM execution_events WHERE tenant_id = :t"), {"t": tenant}).all())
        stored = str(conn.execute(text("SELECT * FROM connected_accounts WHERE tenant_id = :t"), {"t": tenant}).all())
    for value in canaries:
        assert value not in logged, f"logged: {value[:18]}"
        assert value not in errors, f"in an answer: {value[:18]}"
        assert value not in events
        if value != "canary-provider-account":  # the row is keyed by it
            assert value not in stored
        # The e-mail of a ZITADEL actor is the audit middleware's own field; this feature writes no address.
        assert value not in audit, f"audited: {value[:18]}"


def test_connect_attempts_are_rate_limited_per_person(world, client):
    tenant = world.configured()
    guard = InboundGuard(60, clock=lambda: 0.0)  # a standing clock: no refill however slow the machine is
    client.app.dependency_overrides[get_account_guard] = lambda: guard
    answers = [world.start(tenant, "eager").status_code for _ in range(31)]
    assert answers[:30] == [200] * 30 and answers[30] == 429
    assert world.start(tenant, "patient").status_code == 200
    client.app.dependency_overrides.pop(get_account_guard)
