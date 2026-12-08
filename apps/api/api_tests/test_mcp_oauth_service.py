"""The MCP OAuth service: authorize, short-code consent, code and token exchange, refresh rotation, revocation, lockout.
The service is built directly on the test engine with a fake clock; the policy engine is a fake that lets editors and
admins write and admins manage keys."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from eap_iam import Decision, Principal, SignInDeclaration
from eap_oauth_server import pkce, tokens, user_code
from eap_oauth_server.authorize import AuthorizeParams
from sqlalchemy import create_engine, text

from eap_api.mcp_oauth_settings import McpOAuthSettings
from eap_api.services.errors import Forbidden, InvalidInput, NotFound
from eap_api.services.mcp_oauth import (
    AuthorizeRefused,
    AuthorizeStarted,
    ConsentRefused,
    FailureCounter,
    McpOAuthService,
    OAuthProtocolError,
)
from eap_run_store import ApiKeyStore, McpOAuthStore
from eap_run_store.audit import AuditStore

from .run_helpers import PG_URL, requires_pg

pytestmark = requires_pg

BASE = "https://eap.example.test"
RESOURCE = f"{BASE}/api/v1/mcp"
REDIRECT = "https://chat.example.test/cb"
VERIFIER = "v" * 64
# The API-key store checks a backing key's expiry against the real clock, not the injected one, so the fake clock starts
# in the real present: a pinned date would run out. Whole minutes keep the expected times exact.
START = datetime.now(timezone.utc).replace(second=0, microsecond=0)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> None:
        self.now += timedelta(**kw)


class Engine:
    """Editors and admins write; only admins create and revoke keys."""

    async def check(self, principal, action, resource):
        roles = principal.roles
        if resource.kind == "api_key":
            return Decision(allowed="admin" in roles, reason="t")
        if action == "write":
            return Decision(allowed=bool(roles & {"editor", "admin"}), reason="t")
        return Decision(allowed=True, reason="t")


class Authz:
    def __init__(self) -> None:
        from eap_api.services.authz import AuthzService

        self.inner = AuthzService(Engine())

    async def check(self, *a):
        return await self.inner.check(*a)

    async def require(self, *a):
        return await self.inner.require(*a)


def person(tenant: str, name: str = "ada", roles=("editor",)) -> Principal:
    return Principal(
        tenant_id=tenant, kind="user", subject=f"zitadel:{name}", provider="zitadel", roles=frozenset(roles),
        sign_in=SignInDeclaration(personal_api_keys=True), extra={"email": f"{name}@example.test"},
    )


@pytest.fixture
def engine():
    created = create_engine(PG_URL)
    yield created
    created.dispose()


@pytest.fixture
def tenant(engine):
    t = f"test_tenant_{uuid4().hex[:8]}"
    yield t
    with engine.begin() as conn:
        for table in ("mcp_oauth_tokens", "mcp_oauth_codes", "mcp_oauth_grants", "api_keys", "audit_log"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": t})


@pytest.fixture
def clock():
    return Clock()


def make_service(engine, clock, **env):
    settings = McpOAuthSettings.from_env({"EAP_MCP_OAUTH_ENABLED": "true", "EAP_EXTERNAL_BASE_URL": BASE, **env})
    return McpOAuthService(
        McpOAuthStore(engine), ApiKeyStore(engine), Authz(), AuditStore(engine), settings, clock=clock
    ), settings


@pytest.fixture
def svc(engine, clock):
    return make_service(engine, clock)[0]


@pytest.fixture
def client(engine):
    store = McpOAuthStore(engine)
    record = store.create_client(
        name="Chat", redirect_uris=[REDIRECT], auth_method="none", client_secret_hash=None, allowed_scopes=["architect"]
    )
    yield record
    with engine.begin() as conn:
        for table, column in (("mcp_oauth_requests", "client_id"), ("mcp_oauth_grants", "client_id")):
            conn.execute(text(f"DELETE FROM {table} WHERE {column} = :c"), {"c": record.id})
        conn.execute(text("DELETE FROM mcp_oauth_clients WHERE id = :c"), {"c": record.id})


def params(client, **over) -> AuthorizeParams:
    base = dict(
        response_type="code", client_id=client.id, redirect_uri=REDIRECT, state="st", scope="architect",
        code_challenge=pkce.challenge_for(VERIFIER), code_challenge_method="S256", resource=RESOURCE,
    )
    return AuthorizeParams(**{**base, **over})


def run(coro):
    return asyncio.run(coro)


def begin(svc, client, **over) -> AuthorizeStarted:
    started = run(svc.begin_authorize(params(client, **over)))
    assert isinstance(started, AuthorizeStarted), started
    return started


def approve(svc, started, who, ticked=frozenset({"architect"})):
    view = run(svc.lookup_for_consent(started.user_code_display, person=who, address="203.0.113.1"))
    return run(svc.approve(view.request_id, person=who, ticked_scopes=ticked, same_browser=False)).grant, view


def approve_here(svc, started, who):
    """The approval made in the browser that opened the authorize page."""
    view = run(svc.lookup_for_consent(
        started.user_code_display, person=who, address="203.0.113.1", browser_cookie=started.browser_binding_value
    ))
    return run(svc.approve(
        view.request_id, person=who, ticked_scopes=frozenset({"architect"}), same_browser=view.same_browser
    ))


def without_code(redirect_to: str):
    """A redirect as (target, its query without the code's value, the code)."""
    parts = urlsplit(redirect_to)
    query = parse_qs(parts.query)
    (code,) = query.pop("code")
    return (parts.scheme, parts.netloc, parts.path), query, code


def code_of(svc, started) -> str:
    poll = run(svc.poll(started.request_id, started.poll_secret))
    assert poll.status == "approved", poll
    return parse_qs(urlsplit(poll.redirect_to).query)["code"][0]


def form(client, code, **over) -> dict[str, str]:
    base = {
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT, "client_id": client.id,
        "code_verifier": VERIFIER, "resource": RESOURCE,
    }
    return {**base, **over}


def exchange(svc, data, **kw):
    return run(svc.exchange(data, **kw))


def refused(code: str):
    return pytest.raises(OAuthProtocolError, match=code)


def connect(svc, client, tenant, who=None):
    who = who or person(tenant)
    started = begin(svc, client)
    grant, _ = approve(svc, started, who)
    return started, grant, exchange(svc, form(client, code_of(svc, started)))


def audit_rows(engine, tenant):
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT action, actor_kind, resource_id, detail FROM audit_log WHERE tenant_id = :t ORDER BY at"),
            {"t": tenant},
        ).all()


# ---------------------------------------------------------------------------------------------- authorize and poll


def test_the_happy_path_ends_in_a_token_the_store_finds(svc, client, tenant, engine, clock):
    started, grant, issued = connect(svc, client, tenant)
    assert grant.scopes == {"mcp", "architect"} and grant.tenant_id == tenant
    assert issued.token_type == "Bearer" and issued.scope == "architect" and issued.expires_in == 900
    assert tokens.looks_like_access_token(issued.access_token) and tokens.looks_like_refresh_token(issued.refresh_token)
    found = McpOAuthStore(engine).lookup_access(tokens.sha256_hex(issued.access_token), clock.now)
    assert found is not None and found.grant_id == grant.id


def test_a_request_the_client_may_not_make_is_refused_without_a_redirect_when_the_uri_is_unregistered(svc, client):
    refusal = run(svc.begin_authorize(params(client, redirect_uri="https://evil.example.test/cb")))
    assert isinstance(refusal, AuthorizeRefused) and refusal.redirectable is False and refusal.redirect_to is None
    unknown = run(svc.begin_authorize(params(client, client_id="oc_nope")))
    assert isinstance(unknown, AuthorizeRefused) and unknown.redirectable is False


def test_a_refused_request_with_a_registered_uri_redirects_with_the_error_and_the_issuer(svc, client):
    refusal = run(svc.begin_authorize(params(client, scope="manage")))
    assert isinstance(refusal, AuthorizeRefused) and refusal.redirectable is True and refusal.error == "invalid_scope"
    assert refusal.redirect_to.startswith(REDIRECT + "?") and "error=invalid_scope" in refusal.redirect_to
    assert "state=st" in refusal.redirect_to and "iss=" in refusal.redirect_to


def test_a_disabled_client_is_unknown(svc, client, engine):
    McpOAuthStore(engine).update_client(client.id, enabled=False)
    refusal = run(svc.begin_authorize(params(client)))
    assert isinstance(refusal, AuthorizeRefused) and refusal.redirectable is False


def test_poll_is_pending_until_approved_and_only_for_the_holder_of_the_poll_secret(svc, client, tenant):
    started = begin(svc, client)
    assert run(svc.poll(started.request_id, started.poll_secret)).status == "pending"
    assert run(svc.poll(started.request_id, "x" * 43)).status == "expired"
    approve(svc, started, person(tenant))
    poll = run(svc.poll(started.request_id, started.poll_secret))
    assert poll.status == "approved" and "code=" in poll.redirect_to and "state=st" in poll.redirect_to
    assert f"iss={BASE}" in poll.redirect_to.replace("%3A", ":").replace("%2F", "/")


def test_poll_after_the_request_ran_out_is_expired(svc, client, clock):
    started = begin(svc, client)
    clock.advance(seconds=601)
    assert run(svc.poll(started.request_id, started.poll_secret)).status == "expired"


def test_poll_of_a_denied_request_redirects_with_access_denied(svc, client, tenant):
    started = begin(svc, client)
    view = run(svc.lookup_for_consent(started.user_code_display, person=person(tenant), address="a"))
    run(svc.deny(view.request_id, person=person(tenant)))
    poll = run(svc.poll(started.request_id, started.poll_secret))
    assert poll.status == "denied" and "error=access_denied" in poll.redirect_to


# ------------------------------------------------------------------------------- approved in the same browser


def test_a_same_browser_approval_answers_with_the_redirect_and_its_code_redeems(svc, client, tenant):
    started = begin(svc, client)
    done = approve_here(svc, started, person(tenant))
    target, query, code = without_code(done.redirect_to)
    assert target == ("https", "chat.example.test", "/cb")
    assert query == {"state": ["st"], "iss": [f"{BASE}/api/v1/mcp-oauth"]}
    # The waiting page does not deliver a second code, which would replace this one.
    held = run(svc.poll(started.request_id, started.poll_secret))
    assert (held.status, held.redirect_to) == ("approved", None)
    assert run(svc.exchange(form(client, code))).access_token
    after = run(svc.poll(started.request_id, started.poll_secret))
    assert (after.status, after.redirect_to) == ("done", None)


def test_an_approval_from_another_browser_gets_no_redirect(svc, client, tenant):
    started = begin(svc, client)
    who = person(tenant)
    view = run(svc.lookup_for_consent(started.user_code_display, person=who, address="a"))
    done = run(svc.approve(view.request_id, person=who, ticked_scopes=frozenset({"architect"}), same_browser=False))
    assert done.redirect_to is None
    assert run(svc.poll(started.request_id, started.poll_secret)).redirect_to


def test_the_waiting_page_takes_over_when_the_approvers_code_ran_out_unused(svc, client, tenant, clock):
    started = begin(svc, client)
    done = approve_here(svc, started, person(tenant))
    clock.advance(seconds=61)
    poll = run(svc.poll(started.request_id, started.poll_secret))
    assert poll.status == "approved"
    target, query, code = without_code(poll.redirect_to)
    first_target, first_query, first_code = without_code(done.redirect_to)
    assert (target, query) == (first_target, first_query) and code != first_code
    assert run(svc.exchange(form(client, code))).access_token


def test_a_same_browser_denial_answers_with_the_redirect_the_poll_gives(svc, client, tenant):
    started = begin(svc, client)
    who = person(tenant)
    view = run(svc.lookup_for_consent(started.user_code_display, person=who, address="a"))
    redirect = run(svc.deny(view.request_id, person=who, same_browser=True))
    assert redirect == run(svc.poll(started.request_id, started.poll_secret)).redirect_to
    assert "error=access_denied" in redirect and "state=st" in redirect and "code=" not in redirect


def test_a_denial_from_another_browser_gets_no_redirect(svc, client, tenant):
    started = begin(svc, client)
    view = run(svc.lookup_for_consent(started.user_code_display, person=person(tenant), address="a"))
    assert run(svc.deny(view.request_id, person=person(tenant), same_browser=False)) is None


# ------------------------------------------------------------------------------------------------------- consent


def test_approve_after_expiry_creates_nothing(svc, client, tenant, engine, clock):
    started = begin(svc, client)
    view = run(svc.lookup_for_consent(started.user_code_display, person=person(tenant), address="a"))
    clock.advance(seconds=601)
    with pytest.raises(ConsentRefused) as error:
        run(svc.approve(view.request_id, person=person(tenant), ticked_scopes=frozenset({"architect"}), same_browser=True))
    assert error.value.code == "request_not_found"
    assert McpOAuthStore(engine).list_grants(tenant) == []
    assert ApiKeyStore(engine).list(tenant) == []


def test_the_second_approval_of_the_same_code_is_refused(svc, client, tenant, engine):
    started = begin(svc, client)
    who = person(tenant)
    view = run(svc.lookup_for_consent(started.user_code_display, person=who, address="a"))
    run(svc.approve(view.request_id, person=who, ticked_scopes=frozenset({"architect"}), same_browser=False))
    with pytest.raises(ConsentRefused) as error:
        run(svc.approve(view.request_id, person=who, ticked_scopes=frozenset({"architect"}), same_browser=False))
    assert error.value.code == "request_already_decided"
    assert len(McpOAuthStore(engine).list_grants(tenant)) == 1


def test_a_viewer_may_not_approve(svc, client, tenant):
    started = begin(svc, client)
    with pytest.raises(ConsentRefused) as error:
        run(svc.lookup_for_consent(started.user_code_display, person=person(tenant, "vi", ("viewer",)), address="a"))
    assert error.value.code == "forbidden"


def test_a_caller_that_is_not_a_person_may_not_approve(svc, client, tenant):
    started = begin(svc, client)
    robot = Principal(tenant_id=tenant, kind="api_key", subject="k1", provider="apikey", roles=frozenset({"admin"}))
    with pytest.raises(ConsentRefused) as error:
        run(svc.lookup_for_consent(started.user_code_display, person=robot, address="a"))
    assert error.value.code == "forbidden"


def test_ticking_nothing_the_client_asked_for_is_no_scope(svc, client, tenant):
    started = begin(svc, client)
    who = person(tenant)
    view = run(svc.lookup_for_consent(started.user_code_display, person=who, address="a"))
    with pytest.raises(ConsentRefused) as error:
        run(svc.approve(view.request_id, person=who, ticked_scopes=frozenset({"manage"}), same_browser=True))
    assert error.value.code == "no_scope"


def test_the_consent_view_names_the_client_the_redirect_host_and_the_same_browser_fact(svc, client, tenant):
    started = begin(svc, client)
    same = run(svc.lookup_for_consent(
        started.user_code_display, person=person(tenant), address="a", browser_cookie=started.browser_binding_value
    ))
    assert same.client_name == "Chat" and same.redirect_host == "chat.example.test" and same.same_browser is True
    assert same.scopes == ["architect"] and same.resource == RESOURCE
    other = run(svc.lookup_for_consent(started.user_code_display, person=person(tenant), address="a", browser_cookie="x"))
    assert other.same_browser is False


def test_the_request_id_leads_to_the_consent_only_from_the_browser_that_started_it(svc, client, tenant):
    started = begin(svc, client)
    view = run(svc.lookup_for_consent(
        None, request_id=started.request_id, person=person(tenant), address="a",
        browser_cookie=started.browser_binding_value,
    ))
    assert view.request_id == started.request_id and view.same_browser is True
    with pytest.raises(ConsentRefused) as error:
        run(svc.lookup_for_consent(None, request_id=started.request_id, person=person(tenant), address="a"))
    assert error.value.code == "request_not_found"


def test_the_201st_grant_is_refused_and_the_request_stays_pending(engine, clock, client, tenant):
    svc, _ = make_service(engine, clock, EAP_MCP_OAUTH_MAX_GRANTS_PER_TENANT="1")
    who = person(tenant)
    connect(svc, client, tenant, who)
    started = begin(svc, client)
    view = run(svc.lookup_for_consent(started.user_code_display, person=who, address="a"))
    with pytest.raises(ConsentRefused) as error:
        run(svc.approve(view.request_id, person=who, ticked_scopes=frozenset({"architect"}), same_browser=True))
    assert error.value.code == "too_many_grants"
    assert run(svc.poll(started.request_id, started.poll_secret)).status == "pending"


def test_ten_wrong_codes_lock_the_person_out_even_for_the_right_code(svc, client, tenant, clock):
    started = begin(svc, client)
    who = person(tenant)
    for _ in range(10):
        with pytest.raises(ConsentRefused) as error:
            run(svc.lookup_for_consent("AAAA-AAAA", person=who, address="198.51.100.9"))
        assert error.value.code == "request_not_found"
    with pytest.raises(ConsentRefused) as error:
        run(svc.lookup_for_consent(started.user_code_display, person=who, address="198.51.100.10"))
    assert error.value.code == "locked_out"
    clock.advance(minutes=16)
    fresh = begin(svc, client)  # the first request ran out of time meanwhile; the lock did too
    assert run(svc.lookup_for_consent(fresh.user_code_display, person=who, address="198.51.100.10")).client_name == "Chat"


def test_ten_wrong_codes_from_one_address_lock_that_address_for_other_people(svc, client, tenant):
    started = begin(svc, client)
    for n in range(10):
        with pytest.raises(ConsentRefused):
            run(svc.lookup_for_consent("AAAA-AAAA", person=person(tenant, f"p{n}"), address="198.51.100.9"))
    with pytest.raises(ConsentRefused) as error:
        run(svc.lookup_for_consent(started.user_code_display, person=person(tenant, "late"), address="198.51.100.9"))
    assert error.value.code == "locked_out"


def test_the_failure_counter_forgets_outside_its_window():
    clock = Clock()
    counter = FailureCounter(limit=2, window_seconds=60, clock=clock)
    counter.fail("k")
    counter.fail("k")
    assert counter.locked("k")
    clock.advance(seconds=61)
    assert not counter.locked("k")


# ------------------------------------------------------------------------------------------------ code exchange


def test_a_replayed_authorization_code_revokes_the_grant_it_produced(svc, client, tenant, engine):
    started = begin(svc, client)
    approve(svc, started, person(tenant))
    code = code_of(svc, started)
    first = exchange(svc, form(client, code))
    with refused("invalid_grant"):
        exchange(svc, form(client, code))
    grants = McpOAuthStore(engine).list_grants(tenant)
    assert grants[0].revoked_at is not None and grants[0].revoke_reason == "code_replay"
    with refused("invalid_grant"):
        exchange(svc, {"grant_type": "refresh_token", "client_id": client.id, "refresh_token": first.refresh_token})


def test_a_wrong_verifier_is_invalid_grant(svc, client, tenant):
    started = begin(svc, client)
    approve(svc, started, person(tenant))
    with refused("invalid_grant"):
        exchange(svc, form(client, code_of(svc, started), code_verifier="w" * 64))


def test_a_different_redirect_uri_or_client_at_the_token_endpoint_is_invalid_grant(svc, client, tenant, engine):
    started = begin(svc, client)
    approve(svc, started, person(tenant))
    with refused("invalid_grant"):
        exchange(svc, form(client, code_of(svc, started), redirect_uri="https://chat.example.test/other"))


def test_a_resource_other_than_the_control_endpoint_is_invalid_target(svc, client, tenant):
    started = begin(svc, client)
    approve(svc, started, person(tenant))
    with refused("invalid_target"):
        exchange(svc, form(client, code_of(svc, started), resource="https://elsewhere.example.test/mcp"))


def test_an_unknown_grant_type_is_unsupported(svc, client):
    with refused("unsupported_grant_type"):
        exchange(svc, {"grant_type": "password", "client_id": client.id})


@pytest.mark.parametrize("method", ["client_secret_post", "client_secret_basic"])
def test_a_confidential_client_needs_its_secret(engine, clock, tenant, method):
    svc, _ = make_service(engine, clock)
    secret = "s" * 43
    store = McpOAuthStore(engine)
    conf = store.create_client(
        name="Server", redirect_uris=[REDIRECT], auth_method=method, client_secret_hash=tokens.sha256_hex(secret),
        allowed_scopes=["architect"],
    )
    try:
        started = begin(svc, conf)
        approve(svc, started, person(tenant))
        code = code_of(svc, started)
        for creds in ({"client_secret": "wrong"}, {}):
            with refused("invalid_client"):
                exchange(svc, form(conf, code, **creds), basic_auth=None)
        with refused("invalid_client"):
            exchange(svc, form(conf, code), basic_auth=(conf.id, "wrong"))
        # The failed attempts consumed nothing (client auth comes before the code is touched).
        good = (
            exchange(svc, form(conf, code, client_secret=secret)) if method == "client_secret_post"
            else exchange(svc, {k: v for k, v in form(conf, code).items() if k != "client_id"}, basic_auth=(conf.id, secret))
        )
        assert good.access_token
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM mcp_oauth_requests WHERE client_id = :c"), {"c": conf.id})
            conn.execute(text("DELETE FROM mcp_oauth_grants WHERE client_id = :c"), {"c": conf.id})
            conn.execute(text("DELETE FROM mcp_oauth_clients WHERE id = :c"), {"c": conf.id})


def test_the_tokens_never_outlive_the_grant(engine, clock, client, tenant):
    svc, _ = make_service(engine, clock, EAP_MCP_OAUTH_GRANT_MAX_DAYS="1", EAP_MCP_OAUTH_REFRESH_IDLE_DAYS="30")
    _, grant, issued = connect(svc, client, tenant)
    store = McpOAuthStore(engine)
    refresh = store.lookup_refresh(tokens.sha256_hex(issued.refresh_token))
    assert refresh.expires_at == grant.expires_at == START + timedelta(days=1)
    clock.advance(days=1, seconds=1)
    with refused("invalid_grant"):
        exchange(svc, {"grant_type": "refresh_token", "client_id": client.id, "refresh_token": issued.refresh_token})


# ------------------------------------------------------------------------------------------------------ refresh


def refresh_with(svc, client, token):
    return exchange(svc, {"grant_type": "refresh_token", "client_id": client.id, "refresh_token": token})


def test_a_refresh_rotates_and_the_new_pair_works(svc, client, tenant, engine, clock):
    _, grant, issued = connect(svc, client, tenant)
    clock.advance(minutes=5)
    renewed = refresh_with(svc, client, issued.refresh_token)
    assert renewed.refresh_token != issued.refresh_token
    store = McpOAuthStore(engine)
    assert store.lookup_access(tokens.sha256_hex(renewed.access_token), clock.now).grant_id == grant.id
    assert refresh_with(svc, client, renewed.refresh_token).access_token


def test_a_replay_within_the_grace_window_is_refused_without_revoking(svc, client, tenant, engine, clock):
    _, grant, issued = connect(svc, client, tenant)
    renewed = refresh_with(svc, client, issued.refresh_token)
    clock.advance(seconds=30)
    with refused("invalid_grant"):
        refresh_with(svc, client, issued.refresh_token)
    assert McpOAuthStore(engine).get_grant(tenant, grant.id).revoked_at is None
    assert refresh_with(svc, client, renewed.refresh_token).access_token  # the grant still works
    replay = [r for r in audit_rows(engine, tenant) if r.action == "mcp.oauth.refresh.replay"]
    assert replay and replay[0].detail["within_grace"] is True


def test_a_replay_after_the_grace_window_revokes_the_grant(svc, client, tenant, engine, clock):
    _, grant, issued = connect(svc, client, tenant)
    renewed = refresh_with(svc, client, issued.refresh_token)
    clock.advance(seconds=61)
    with refused("invalid_grant"):
        refresh_with(svc, client, issued.refresh_token)
    revoked = McpOAuthStore(engine).get_grant(tenant, grant.id)
    assert revoked.revoked_at is not None and revoked.revoke_reason == "refresh_replay"
    with refused("invalid_grant"):
        refresh_with(svc, client, renewed.refresh_token)
    replay = [r for r in audit_rows(engine, tenant) if r.action == "mcp.oauth.refresh.replay"]
    assert replay[-1].detail["within_grace"] is False


def test_an_unknown_or_malformed_refresh_token_is_invalid_grant(svc, client):
    with refused("invalid_grant"):
        refresh_with(svc, client, "ert_" + "a" * 43)
    with refused("invalid_grant"):
        refresh_with(svc, client, "not-a-token")


# ----------------------------------------------------------------------------------------------------- revoke


def test_revoking_either_token_ends_the_grant_and_always_succeeds(svc, client, tenant, engine, clock):
    _, grant, issued = connect(svc, client, tenant)
    run(svc.revoke("ert_" + "z" * 43))  # unknown: still fine (RFC 7009)
    run(svc.revoke("garbage"))
    run(svc.revoke(issued.access_token))
    store = McpOAuthStore(engine)
    assert store.get_grant(tenant, grant.id).revoked_at is not None
    assert store.lookup_access(tokens.sha256_hex(issued.access_token), clock.now) is None
    run(svc.revoke(issued.access_token))


# ------------------------------------------------------------------------------------------------------- admin


def test_a_grant_is_listed_and_revoked_by_its_owner_or_a_tenant_admin_only(svc, client, tenant, engine):
    ada = person(tenant, "ada")
    _, grant, _ = connect(svc, client, tenant, ada)
    assert [g.id for g in run(svc.list_my_grants(ada))] == [grant.id]
    assert run(svc.list_my_grants(person(tenant, "ed"))) == []
    with pytest.raises(Forbidden):
        run(svc.list_grants(ada))  # an editor sees her own, not the tenant's
    admin = person(tenant, "root", ("admin",))
    assert [g.id for g in run(svc.list_grants(admin))] == [grant.id]
    with pytest.raises(NotFound):
        run(svc.revoke_grant(person(tenant, "ed"), grant.id, "no"))
    run(svc.revoke_grant(admin, grant.id, "left the company"))
    assert McpOAuthStore(engine).get_grant(tenant, grant.id).revoked_at is not None
    run(svc.revoke_grant(ada, grant.id, "again"))  # idempotent for the owner too


def test_clients_belong_to_the_platform_and_only_its_listed_admins_manage_them(engine, clock, tenant):
    svc, _ = make_service(engine, clock, EAP_MCP_OAUTH_CLIENT_ADMINS="zitadel:root")
    root, other = person(tenant, "root", ("admin",)), person(tenant, "ada", ("admin",))
    with pytest.raises(Forbidden):
        run(svc.create_client(other, name="X", redirect_uris=[REDIRECT], auth_method="none", allowed_scopes=["architect"]))
    made = None
    try:
        made, secret = run(svc.create_client(
            root, name="Conf", redirect_uris=[REDIRECT], auth_method="client_secret_post", allowed_scopes=["architect"]
        ))
        assert secret and made.client_secret_hash == tokens.sha256_hex(secret)
        assert made.id in [c.id for c in run(svc.list_clients(root))]
        assert run(svc.update_client(root, made.id, enabled=False)).enabled is False
        with pytest.raises(Forbidden):
            run(svc.list_clients(other))
        with pytest.raises(Exception, match="redirect"):
            run(svc.create_client(root, name="Bad", redirect_uris=["http://chat.example.test/cb"], auth_method="none",
                                  allowed_scopes=["architect"]))
    finally:
        if made is not None:
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM mcp_oauth_clients WHERE id = :c"), {"c": made.id})


def test_nobody_manages_clients_when_no_admin_is_listed(svc, tenant):
    with pytest.raises(Forbidden):
        run(svc.list_clients(person(tenant, "root", ("admin",))))


# ------------------------------------------------------------------------------------------- editing a client

NEW_REDIRECT = "https://chat.example.test/connector/oauth/abc123"


@pytest.fixture
def admin(engine, clock):
    """A service whose client admin is `root`."""
    return make_service(engine, clock, EAP_MCP_OAUTH_CLIENT_ADMINS="zitadel:root")[0]


@pytest.fixture
def root(tenant):
    return person(tenant, "root", ("admin",))


def refresh_form(client, token):
    return {"grant_type": "refresh_token", "client_id": client.id, "refresh_token": token}


def field_of(refusal) -> tuple[str, str]:
    (error,) = refusal.value.detail_object
    return error["loc"][-1], error["msg"]


def test_each_field_of_a_client_is_edited_and_the_rest_stays(admin, root, client):
    renamed = run(admin.update_client(root, client.id, name="ChatGPT"))
    assert renamed.name == "ChatGPT" and renamed.redirect_uris == (REDIRECT,) and renamed.allowed_scopes == {"architect"}
    moved = run(admin.update_client(root, client.id, redirect_uris=[NEW_REDIRECT, REDIRECT]))
    assert moved.redirect_uris == (NEW_REDIRECT, REDIRECT) and moved.name == "ChatGPT"
    widened = run(admin.update_client(root, client.id, allowed_scopes=["architect", "mcp"]))
    assert widened.allowed_scopes == {"architect", "mcp"} and widened.redirect_uris == (NEW_REDIRECT, REDIRECT)
    assert (widened.id, widened.token_endpoint_auth_method, widened.loopback_allowed) == (client.id, "none", False)
    assert begin(admin, client, redirect_uri=NEW_REDIRECT).client_name == "ChatGPT"


@pytest.mark.parametrize("uri", [
    "http://chat.example.test/cb", "http://localhost:8123/cb", "https://chat.example.test/cb#part", "https:///cb", "/cb",
    "custom-app://cb",
])
def test_an_edit_refuses_the_redirect_uris_that_registration_refuses(admin, root, client, engine, uri):
    with pytest.raises(InvalidInput) as refusal:
        run(admin.update_client(root, client.id, redirect_uris=[REDIRECT, uri]))
    assert field_of(refusal)[0] == "redirect_uris" and "https" in field_of(refusal)[1]
    assert McpOAuthStore(engine).get_client(client.id).redirect_uris == (REDIRECT,)
    with pytest.raises(InvalidInput):
        run(admin.create_client(root, name="Bad", redirect_uris=[uri], auth_method="none", allowed_scopes=["architect"]))


def test_a_loopback_client_keeps_its_loopback_rule_when_edited(admin, root, engine):
    made, _ = run(admin.create_client(
        root, name="Desktop", redirect_uris=[REDIRECT], auth_method="none", allowed_scopes=["architect"],
        loopback_allowed=True,
    ))
    try:
        after = run(admin.update_client(root, made.id, redirect_uris=["http://127.0.0.1:8123/cb"]))
        assert after.redirect_uris == ("http://127.0.0.1:8123/cb",)
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM mcp_oauth_clients WHERE id = :c"), {"c": made.id})


def test_scopes_above_the_operator_cap_are_refused_on_edit_and_on_registration(admin, root, client, engine, clock):
    for scopes in (["architect", "manage"], ["bogus"]):
        with pytest.raises(InvalidInput) as refusal:
            run(admin.update_client(root, client.id, allowed_scopes=scopes))
        assert field_of(refusal)[0] == "allowed_scopes"
        with pytest.raises(InvalidInput):
            run(admin.create_client(root, name="Wide", redirect_uris=[REDIRECT], auth_method="none", allowed_scopes=scopes))
    assert McpOAuthStore(engine).get_client(client.id).allowed_scopes == {"architect"}
    wide, _ = make_service(
        engine, clock, EAP_MCP_OAUTH_CLIENT_ADMINS="zitadel:root", EAP_MCP_OAUTH_MAX_SCOPES="mcp architect manage"
    )
    assert run(wide.update_client(root, client.id, allowed_scopes=["manage"])).allowed_scopes == {"manage"}
    # The cap lowered afterwards: the other fields can still be edited without touching the scopes.
    assert run(admin.update_client(root, client.id, name="Still editable")).allowed_scopes == {"manage"}


def test_a_blank_name_is_refused(admin, root, client):
    with pytest.raises(InvalidInput) as refusal:
        run(admin.update_client(root, client.id, name="   "))
    assert field_of(refusal)[0] == "name"


def test_only_a_client_admin_who_is_a_tenant_admin_edits_a_client(admin, root, client, tenant, engine):
    for who in (person(tenant, "ada", ("admin",)), person(tenant, "root", ("editor",))):
        with pytest.raises(Forbidden):
            run(admin.update_client(who, client.id, name="Taken over"))
    assert McpOAuthStore(engine).get_client(client.id).name == "Chat"
    with pytest.raises(NotFound):
        run(admin.update_client(root, "oc_missing", name="x"))


def test_an_edit_is_audited_with_the_changed_fields_and_never_a_secret(admin, root, engine, tenant):
    made, secret = run(admin.create_client(
        root, name="Server", redirect_uris=[REDIRECT], auth_method="client_secret_post", allowed_scopes=["architect"]
    ))
    try:
        run(admin.update_client(root, made.id, name="Server", redirect_uris=[NEW_REDIRECT], allowed_scopes=["mcp"]))
        run(admin.update_client(root, made.id, name="Server"))  # nothing changes: nothing to record
        run(admin.update_client(root, made.id, enabled=False))
        rows = [r for r in audit_rows(engine, tenant) if r.resource_id == made.id]
        assert sorted(r.action for r in rows) == [
            "mcp.oauth.client.create", "mcp.oauth.client.disable", "mcp.oauth.client.update"
        ]
        (updated,) = [r for r in rows if r.action == "mcp.oauth.client.update"]
        assert updated.actor_kind == "user" and updated.detail == {
            "client": made.id, "changed": "redirect_uris allowed_scopes", "redirect_uris": NEW_REDIRECT,
            "previous_redirect_uris": REDIRECT, "scope": "mcp",
        }
        for row in rows:
            assert secret not in str(row.detail) and tokens.sha256_hex(secret) not in str(row.detail)
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM mcp_oauth_clients WHERE id = :c"), {"c": made.id})


def test_an_existing_connection_still_refreshes_after_its_redirect_uri_is_replaced(admin, root, client, tenant):
    _, grant, issued = connect(admin, client, tenant)
    run(admin.update_client(root, client.id, redirect_uris=[NEW_REDIRECT]))
    again = exchange(admin, refresh_form(client, issued.refresh_token))
    assert tokens.looks_like_access_token(again.access_token) and again.scope == "architect"


def test_a_pending_request_whose_redirect_uri_was_removed_cannot_be_approved(admin, root, client, tenant):
    who = person(tenant)
    started = begin(admin, client)
    view = run(admin.lookup_for_consent(started.user_code_display, person=who, address="203.0.113.1"))
    run(admin.update_client(root, client.id, redirect_uris=[NEW_REDIRECT]))
    with pytest.raises(ConsentRefused, match="request not found"):
        run(admin.lookup_for_consent(started.user_code_display, person=who, address="203.0.113.1"))
    with pytest.raises(ConsentRefused, match="request not found"):
        run(admin.approve(view.request_id, person=who, ticked_scopes=frozenset({"architect"}), same_browser=True))
    waiting = run(admin.poll(started.request_id, started.poll_secret))
    assert waiting.status == "expired" and waiting.redirect_to is None


def test_nothing_is_sent_to_a_removed_redirect_uri_after_the_decision(admin, root, client, tenant):
    who = person(tenant)
    approved, denied, refused_here = begin(admin, client), begin(admin, client), begin(admin, client)
    approve(admin, approved, who)
    run(admin.deny(denied.request_id, person=who))
    run(admin.update_client(root, client.id, redirect_uris=[NEW_REDIRECT]))
    for started in (approved, denied):
        state = run(admin.poll(started.request_id, started.poll_secret))
        assert state.status == "expired" and state.redirect_to is None
    assert run(admin.deny(refused_here.request_id, person=who, same_browser=True)) is None


def test_a_code_made_before_its_redirect_uri_was_removed_cannot_be_redeemed(admin, root, client, tenant):
    started = begin(admin, client)
    _, _, code = without_code(approve_here(admin, started, person(tenant)).redirect_to)
    run(admin.update_client(root, client.id, redirect_uris=[NEW_REDIRECT]))
    with refused("invalid_grant"):
        exchange(admin, form(client, code))


def test_narrowed_client_scopes_narrow_what_a_pending_request_can_be_approved_for(admin, root, client, tenant):
    who = person(tenant)
    run(admin.update_client(root, client.id, allowed_scopes=["architect", "mcp"]))
    started = begin(admin, client, scope="architect mcp")
    run(admin.update_client(root, client.id, allowed_scopes=["mcp"]))
    view = run(admin.lookup_for_consent(started.user_code_display, person=who, address="203.0.113.1"))
    assert view.scopes == ["mcp"]
    with pytest.raises(ConsentRefused, match="no scope"):
        run(admin.approve(view.request_id, person=who, ticked_scopes=frozenset({"architect"}), same_browser=False))
    done = run(admin.approve(view.request_id, person=who, ticked_scopes=frozenset({"architect", "mcp"}), same_browser=False))
    assert done.grant.scopes == {"mcp"}


# ------------------------------------------------------------------------------------------- deleting a client


def test_deleting_a_client_ends_its_connections_and_refuses_its_id(admin, root, client, tenant, engine, clock):
    _, grant, issued = connect(admin, client, tenant)
    pending = begin(admin, client)
    who = person(tenant)
    view = run(admin.lookup_for_consent(pending.user_code_display, person=who, address="203.0.113.1"))
    approved = begin(admin, client)
    approve(admin, approved, who)
    code = code_of(admin, approved)
    assert run(admin.active_connections())[client.id] == 2

    run(admin.delete_client(root, client.id))

    store = McpOAuthStore(engine)
    ended = store.get_grant(tenant, grant.id)
    assert ended.revoked_at is not None and ended.revoke_reason == "its client was deleted"
    assert ApiKeyStore(engine).get(tenant, grant.backing_key_id).revoked_at is not None
    assert store.lookup_access(tokens.sha256_hex(issued.access_token), clock.now) is None
    for data in (refresh_form(client, issued.refresh_token), form(client, code)):
        with refused("invalid_client"):
            exchange(admin, data)
    refusal = run(admin.begin_authorize(params(client)))
    assert isinstance(refusal, AuthorizeRefused) and not refusal.redirectable and refusal.redirect_to is None
    with pytest.raises(ConsentRefused, match="request not found"):
        run(admin.approve(view.request_id, person=who, ticked_scopes=frozenset({"architect"}), same_browser=False))
    assert run(admin.poll(pending.request_id, pending.poll_secret)).status == "expired"
    assert client.id not in [c.id for c in run(admin.list_clients(root))]
    # A person's own list still says which app the ended connection was.
    assert run(admin.client_names([ended])) == {client.id: "Chat"}
    for call in (admin.delete_client(root, client.id), admin.update_client(root, client.id, name="Back")):
        with pytest.raises(NotFound):
            run(call)


def test_a_deletion_is_audited_once_and_each_ended_connection_says_why(admin, root, client, tenant, engine):
    _, first, _ = connect(admin, client, tenant)
    _, second, _ = connect(admin, client, tenant, who=person(tenant, "bo"))
    run(admin.delete_client(root, client.id))
    rows = audit_rows(engine, tenant)
    (deleted,) = [r for r in rows if r.action == "mcp.oauth.client.delete"]
    assert deleted.actor_kind == "user" and deleted.resource_id == client.id
    assert deleted.detail == {"client": client.id, "name": "Chat", "count": 2}
    revoked = [r for r in rows if r.action == "mcp.oauth.grant.revoke"]
    assert sorted(r.resource_id for r in revoked) == sorted([first.id, second.id])
    assert {r.detail["reason"] for r in revoked} == {"client_deleted"}


def test_only_a_client_admin_who_is_a_tenant_admin_deletes_a_client(admin, root, client, tenant, engine):
    _, grant, _ = connect(admin, client, tenant)
    for who in (person(tenant, "ada", ("admin",)), person(tenant, "root", ("editor",))):
        with pytest.raises(Forbidden):
            run(admin.delete_client(who, client.id))
    assert McpOAuthStore(engine).get_client(client.id) is not None
    assert McpOAuthStore(engine).get_grant(tenant, grant.id).revoked_at is None
    with pytest.raises(NotFound):
        run(admin.delete_client(root, "oc_missing"))


# --------------------------------------------------------------------------------------------------- audit


def test_the_audit_rows_name_the_grant_and_the_client_and_never_a_secret(svc, client, tenant, engine, clock):
    _, grant, issued = connect(svc, client, tenant)
    refresh_with(svc, client, issued.refresh_token)
    rows = audit_rows(engine, tenant)
    actions = [r.action for r in rows]
    assert {"mcp.oauth.consent.granted", "mcp.oauth.token.issue", "mcp.oauth.token.refresh"} <= set(actions)
    for row in rows:
        assert row.resource_id == grant.id
        assert row.detail["grant"] == grant.id and row.detail["client"] == client.id
        assert not {"code", "token", "user_code", "state"} & set(row.detail)
        assert "eat_" not in str(row.detail) and "ert_" not in str(row.detail)
