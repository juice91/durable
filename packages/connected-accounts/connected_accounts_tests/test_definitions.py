"""The shipped provider definitions: what Google may be asked for, who may receive its tokens, and the vetted apps."""

from __future__ import annotations

from urllib.parse import urlsplit

from eap_connected_accounts import DIRECTORY, PROVIDERS, provider


def test_google_endpoints_are_https_on_declared_hosts():
    google = provider("google")
    for url in (google.authorize_url, google.token_url, google.revoke_url, google.userinfo_url):
        parts = urlsplit(url)
        assert parts.scheme == "https" and parts.hostname
    assert {urlsplit(u).hostname for u in (google.token_url, google.revoke_url, google.userinfo_url)} <= google.api_hosts
    assert google.resource_hosts == {
        "gmailmcp.googleapis.com", "calendarmcp.googleapis.com", "drivemcp.googleapis.com"
    }


def test_sending_is_defined_but_not_released():
    google = provider("google")
    assert google.capabilities["gmail.send"].released is False
    assert google.capabilities["gmail.send"].kind == "outward"
    assert google.capabilities["gmail.read"].released and google.capabilities["gmail.draft"].released


def test_scopes_for_adds_identity_and_never_repeats():
    google = provider("google")
    scopes = google.scopes_for(["gmail.read", "gmail.draft"])
    assert scopes[:2] == ("openid", "email")
    assert {
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
    } <= set(scopes)
    assert len(scopes) == len(set(scopes))


def test_capabilities_granted_follows_the_scopes_the_provider_answered():
    google = provider("google")
    granted = google.granted_capabilities(["openid", "email", "https://www.googleapis.com/auth/gmail.readonly"])
    assert granted == ("gmail.read",)


def test_every_directory_app_asks_only_released_capabilities_of_its_provider():
    assert {entry.id for entry in DIRECTORY.values()} == {"gmail", "google-calendar", "google-drive"}
    for entry in DIRECTORY.values():
        definition = PROVIDERS[entry.provider]
        assert entry.capabilities
        assert all(definition.capabilities[c].released for c in entry.capabilities)


def test_an_unknown_provider_is_none():
    assert provider("nobody") is None
