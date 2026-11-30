"""The OAuth client against the fake provider: PKCE, single-use codes, errors by code only."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from eap_connected_accounts import OAuthClient, OAuthError, new_pkce, provider
from eap_connected_accounts.testing import FakeProvider

GOOGLE = provider("google")
SCOPES = GOOGLE.scopes_for(["gmail.read"])


@pytest.fixture
def fake():
    return FakeProvider(client_id="client-1", client_secret="secret-1")


def client_for(fake, secret="secret-1"):
    return OAuthClient(GOOGLE, "client-1", secret, http=fake.http_client)


def test_the_authorize_url_carries_state_pkce_offline_and_consent(fake):
    verifier, challenge = new_pkce()
    url = client_for(fake).authorize_url(
        redirect_uri="https://api.example.test/cb", state="st", challenge=challenge, scopes=SCOPES,
        login_hint=None, incremental=False,
    )
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == GOOGLE.authorize_url
    assert query["response_type"] == "code" and query["state"] == "st"
    assert query["code_challenge"] == challenge and query["code_challenge_method"] == "S256"
    assert query["access_type"] == "offline" and query["prompt"] == "consent"
    assert query["scope"].split() == list(SCOPES)
    assert "include_granted_scopes" not in query and "login_hint" not in query
    assert verifier not in url and "secret-1" not in url


def test_incremental_consent_sends_the_hint_and_keeps_granted_scopes(fake):
    _, challenge = new_pkce()
    url = client_for(fake).authorize_url(
        redirect_uri="https://api.example.test/cb", state="st", challenge=challenge, scopes=SCOPES,
        login_hint="person@example.test", incremental=True,
    )
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert query["include_granted_scopes"] == "true" and query["login_hint"] == "person@example.test"


async def start(fake, **consent):
    verifier, challenge = new_pkce()
    url = client_for(fake).authorize_url(
        redirect_uri="https://api.example.test/cb", state="st", challenge=challenge, scopes=SCOPES,
        login_hint=None, incremental=False,
    )
    return verifier, fake.consent(url, **consent)


async def test_exchange_returns_tokens_and_scopes_and_userinfo_names_the_account(fake):
    verifier, code = await start(fake, sub="acct-1", email="person@example.test")
    client = client_for(fake)
    tokens = await client.exchange(code, verifier, "https://api.example.test/cb")
    assert tokens.access_token and tokens.refresh_token and tokens.expires_in > 0
    assert set(tokens.scopes) == set(SCOPES)
    identity = await client.userinfo(tokens.access_token)
    assert (identity.account_id, identity.address) == ("acct-1", "person@example.test")
    assert tokens.access_token not in repr(tokens) and tokens.refresh_token not in repr(tokens)
    assert "person@example.test" not in repr(identity)


async def test_a_wrong_pkce_verifier_is_refused(fake):
    _, code = await start(fake)
    with pytest.raises(OAuthError) as caught:
        await client_for(fake).exchange(code, "wrong-" + "x" * 60, "https://api.example.test/cb")
    assert caught.value.code == "invalid_grant"


async def test_a_code_works_once(fake):
    verifier, code = await start(fake)
    client = client_for(fake)
    await client.exchange(code, verifier, "https://api.example.test/cb")
    with pytest.raises(OAuthError):
        await client.exchange(code, verifier, "https://api.example.test/cb")


async def test_a_wrong_client_secret_is_invalid_client(fake):
    verifier, code = await start(fake)
    with pytest.raises(OAuthError) as caught:
        await client_for(fake, secret="nope").exchange(code, verifier, "https://api.example.test/cb")
    assert caught.value.code == "invalid_client"


@pytest.mark.parametrize("failure", ["server_error", "timeout", "not_json"])
async def test_a_failing_provider_is_unavailable_and_says_no_more(fake, failure):
    fake.fail = failure
    with pytest.raises(OAuthError) as caught:
        await client_for(fake).refresh("some-refresh-token-value")
    assert caught.value.code == "provider_unavailable"
    assert "some-refresh-token-value" not in str(caught.value) and "boom-body" not in str(caught.value)


async def test_revoke_ends_the_refresh_token_and_is_true_for_one_already_gone(fake):
    refresh = fake.issue(sub="acct-1", scopes=SCOPES)
    client = client_for(fake)
    await client.revoke(refresh)
    with pytest.raises(OAuthError) as caught:
        await client.refresh(refresh)
    assert caught.value.code == "invalid_grant"
    await client.revoke(refresh)  # already revoked: nothing to end, not a failure


async def test_the_default_http_client_refuses_a_host_outside_the_definition():
    client = OAuthClient(GOOGLE, "client-1", "secret-1")
    async with client._http() as http:
        with pytest.raises(Exception) as caught:
            await http.get("https://elsewhere.example.test/token")
    assert "url_host_not_allowed" in str(caught.value)


@pytest.mark.parametrize("error", [{"code": 400}, ["invalid_grant"], 400, 1.5, True])
async def test_an_error_field_that_is_not_a_string_is_the_code_other(error):
    answer = httpx2.Response(400, json={"error": error, "error_description": {"detail": "no"}})
    transport = httpx2.MockTransport(lambda request: answer)
    client = OAuthClient(
        provider("google"), "client-1", "secret-1", http=lambda: httpx2.AsyncClient(transport=transport)
    )
    with pytest.raises(OAuthError) as caught:
        await client.refresh("fake-refresh-1")
    assert (caught.value.code, caught.value.status) == ("other", 400)


@pytest.mark.parametrize("body", [{}, {"error": None}, {"error": "access_denied"}])
async def test_a_refusal_without_a_known_error_is_provider_refused(body):
    transport = httpx2.MockTransport(lambda request: httpx2.Response(400, json=body))
    client = OAuthClient(
        provider("google"), "client-1", "secret-1", http=lambda: httpx2.AsyncClient(transport=transport)
    )
    with pytest.raises(OAuthError) as caught:
        await client.refresh("fake-refresh-1")
    assert caught.value.code == "provider_refused"

@pytest.mark.parametrize("code", ["invalid_grant", "invalid_client", "provider_refused", "response_invalid"])
def test_an_error_keeps_a_short_oauth_error_code(code):
    assert OAuthError(code, "token refresh").code == code
