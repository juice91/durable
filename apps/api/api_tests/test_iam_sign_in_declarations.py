"""What the identity plug-ins declare decides what a sign-in may do; no service knows a plug-in by name
(docs/iam.md, "What a plug-in declares").

The table keeps every shipped plug-in's behaviour: who may hold personal API keys and who may hold connected accounts.
The fake `acme` plug-ins show that a new identity provider needs no core change, and that one declaring nothing is not a
person."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from eap_db.testing import delete_tenant_rows
from eap_iam import (
    EXTRA_DEV_BEARER,
    GROUP_IDENTITY,
    GROUP_MEMBERSHIP,
    Member,
    MembershipDeclaration,
    Principal,
    SignInDeclaration,
    account_subject_prefixes,
    sign_in_declaration,
)
from eap_iam.registry import clear_local, register_local
from eap_iam_apikey.provider import ApiKeyIdentityProvider
from eap_iam_cfaccess import CfAccessProvider
from eap_iam_devloopback import DevLoopbackProvider
from eap_iam_localadmin.membership import LocalAdminMembership
from eap_iam_localadmin.provider import LocalAdminProvider
from eap_iam_webhook.provider import WebhookSignatureProvider
from eap_iam_zitadel.membership import ZitadelMembership
from eap_iam_zitadel.provider import ZitadelProvider

from eap_api.app import create_app
from eap_api.services.connected_accounts import member_subjects, require_person
from eap_api.services.errors import Forbidden
from eap_api.services.personal_api_keys import PersonalApiKeyService

from .run_helpers import PG_URL, hard_timeout, requires_pg

API = "/api/v1"


class NoKeys:
    def list_owned(self, tenant, subject):
        return []


def holds_personal_keys(principal: Principal) -> bool:
    try:
        asyncio.run(PersonalApiKeyService(NoKeys(), None).list(principal))
    except Forbidden as refused:
        assert refused.code == "not_a_person"
        return False
    return True


def holds_connected_accounts(principal: Principal) -> bool:
    try:
        require_person(principal)
    except Forbidden as refused:
        assert refused.code == "not_a_person"
        return False
    return True


# (the plug-in's provider, the principal kind and `provider` string it makes, personal keys, connected accounts)
SHIPPED = [
    (ZitadelProvider, "user", "zitadel", True, True),
    (ZitadelProvider, "service", "zitadel", False, False),
    (LocalAdminProvider, "user", "localadmin", True, True),
    # Cloudflare Access: neither, as before. Its principals say `cf-access`, which the old list of personal-key
    # providers (`cfaccess`) never matched; its subject is an e-mail address, so it holds no connected accounts.
    (CfAccessProvider, "user", "cf-access", False, False),
    (DevLoopbackProvider, "user", "loopback-dev", False, False),
    (ApiKeyIdentityProvider, "api_key", "api-key", False, False),
    (ApiKeyIdentityProvider, "run", "architect-run-token", False, False),
    (WebhookSignatureProvider, "webhook", "webhook-hmac", False, False),
]


@pytest.mark.parametrize(("plugin", "kind", "provider", "keys", "accounts"), SHIPPED)
def test_every_shipped_plugin_keeps_its_behaviour(plugin, kind, provider, keys, accounts):
    assert isinstance(plugin.__dict__.get("sign_in_declaration"), SignInDeclaration), "each plug-in declares explicitly"
    principal = Principal(
        tenant_id="t", kind=kind, subject="s", provider=provider, sign_in=plugin.sign_in_declaration,
    )
    assert holds_personal_keys(principal) is keys
    assert holds_connected_accounts(principal) is accounts


def test_a_principal_nobody_declared_anything_about_is_not_a_person():
    """Principals the platform builds itself (the owner of a personal key, a compatibility principal) and any provider
    name: nothing follows from the name."""
    for provider in ("zitadel", "localadmin", "cfaccess", "compat", "fake"):
        principal = Principal(tenant_id="t", kind="user", subject="s", provider=provider)
        assert not holds_personal_keys(principal) and not holds_connected_accounts(principal)


@pytest.mark.parametrize(("mode", "allowed"), [("dev", True), ("production", False)])
def test_the_dev_bearer_holds_accounts_in_dev_mode_only_and_never_keys(monkeypatch, mode, allowed):
    monkeypatch.setenv("EAP_AUTH_MODE", mode)
    principal = Principal(
        tenant_id="t", kind="user", subject="s", provider="loopback-dev",
        sign_in=DevLoopbackProvider.sign_in_declaration, extra={EXTRA_DEV_BEARER: True},
    )
    assert holds_connected_accounts(principal) is allowed
    assert not holds_personal_keys(principal)


def test_the_shipped_account_prefixes_find_a_member_as_before():
    providers = [ZitadelProvider(None), LocalAdminProvider.__new__(LocalAdminProvider), CfAccessProvider.__new__(CfAccessProvider)]
    prefixes = account_subject_prefixes(providers)
    assert prefixes == ("localadmin:", "zitadel:")
    assert member_subjects("42", prefixes) == ("42", "localadmin:42", "zitadel:42")
    assert member_subjects("zitadel:42", prefixes) == ("zitadel:42",)


def test_the_shipped_display_text_is_what_studio_showed():
    shown = {
        plugin: (plugin.sign_in_declaration.display_name, plugin.sign_in_declaration.sign_in_label)
        for plugin in (ZitadelProvider, LocalAdminProvider, CfAccessProvider, DevLoopbackProvider, ApiKeyIdentityProvider)
    }
    assert shown == {
        ZitadelProvider: ("ZITADEL", "ZITADEL single sign-on"),
        LocalAdminProvider: ("Built-in admin", "Built-in admin account"),
        CfAccessProvider: ("Access", "Cloudflare Access"),
        DevLoopbackProvider: ("Loopback dev", "Dev bearer (SSH loopback)"),
        ApiKeyIdentityProvider: ("API key", "API key"),
    }
    assert ZitadelProvider.sign_in_declaration.subject_label == "ZITADEL user"
    assert LocalAdminProvider.sign_in_declaration.subject_label is None  # its subjects read as they are
    assert ZitadelMembership.membership_declaration == MembershipDeclaration(display_name="ZITADEL", subject_prefix="zitadel:")
    assert LocalAdminMembership.membership_declaration == MembershipDeclaration(
        display_name="Built-in admin", subject_prefix="localadmin:",
        about="This deployment has one built-in admin account.",
        read_only_note="Read only. For several users or roles, switch this deployment to ZITADEL.",
    )
    assert sign_in_declaration(ZitadelProvider(None)).account_url is None  # dormant: no issuer, no page


# --- a new identity provider, with no core change -----------------------------------------------------------------------


class Acme:
    """`Authorization: Bearer <name>:<tenant>:<user>`, subject `acme:<user>`."""

    kinds = frozenset({"user"})

    def __init__(self, name: str, declaration: SignInDeclaration | None) -> None:
        self.name = name
        if declaration is not None:
            self.sign_in_declaration = declaration

    async def authenticate(self, request):
        header = request.header("authorization") or ""
        if not header.startswith(f"Bearer {self.name}:"):
            return None
        _, tenant, user = header.removeprefix("Bearer ").split(":", 2)
        return Principal(tenant_id=tenant, kind="user", subject=f"acme:{user}", provider="acme-sso")


ACME = SignInDeclaration(
    personal_api_keys=True, connected_accounts=True, subject_prefix="acme:", display_name="Acme",
    sign_in_label="Acme sign-in", account_url="https://id.example.test/account", subject_label="Acme user",
)


class Directory:
    name = "acme"
    mutable = False
    membership_declaration = MembershipDeclaration(
        display_name="Acme Directory", subject_prefix="acme:", about="About Acme.", read_only_note="Ask Acme.",
    )

    async def roles_of(self, tenant_id, subject):
        return frozenset({"admin"})

    async def list_members(self, tenant_id):
        return [Member(id="ada", roles=("admin",))]


@pytest.fixture
def acme(monkeypatch):
    from eap_secrets import KEY_ENV, generate_key

    clear_local()
    monkeypatch.setenv(KEY_ENV, generate_key())
    monkeypatch.setenv("EAP_IAM_IDENTITY", "acme,quiet,apikey")
    monkeypatch.setenv("EAP_IAM_MEMBERSHIP", "acme")
    register_local(GROUP_IDENTITY, "acme", lambda ctx: Acme("acme", ACME))
    register_local(GROUP_IDENTITY, "quiet", lambda ctx: Acme("quiet", None))
    register_local(GROUP_MEMBERSHIP, "acme", lambda ctx: Directory())
    tenant = f"t{uuid.uuid4().hex[:10]}"
    with hard_timeout(90):
        app = create_app(database_url=PG_URL)
        with TestClient(app, client=("10.42.0.9", 40000)) as client:
            yield SimpleNamespace(
                client=client, tenant=tenant,
                auth=lambda who="acme": {"Authorization": f"Bearer {who}:{tenant}:ada"},
            )
        engine = app.state.database_engine
        with engine.begin() as conn:
            delete_tenant_rows(conn, tenant, "api_keys", "audit_log")
        engine.dispose()
    clear_local()


@requires_pg
def test_a_plugin_that_declares_a_person_gets_keys_and_connected_accounts(acme):
    made = acme.client.post(f"{API}/iam/me/api-keys", json={"name": "laptop"}, headers=acme.auth())
    assert made.status_code == 201, made.text
    mine = acme.client.get(f"{API}/me/connections", headers=acme.auth())
    assert mine.status_code == 200, mine.text


@requires_pg
def test_a_plugin_that_declares_nothing_gets_neither(acme):
    for response in (
        acme.client.post(f"{API}/iam/me/api-keys", json={"name": "laptop"}, headers=acme.auth("quiet")),
        acme.client.get(f"{API}/me/connections", headers=acme.auth("quiet")),
    ):
        assert (response.status_code, response.json()["code"]) == (403, "not_a_person"), response.text


@requires_pg
def test_capabilities_carry_the_declared_text_and_account_page(acme):
    body = acme.client.get(f"{API}/iam/capabilities", headers=acme.auth()).json()
    assert body["me"]["sign_in"] == {
        "display_name": "Acme", "label": "Acme sign-in", "account_url": "https://id.example.test/account",
        "personal_api_keys": True, "connected_accounts": True,
    }
    by_name = {p["name"]: p for p in body["identity"]}
    assert (by_name["acme"]["display_name"], by_name["acme"]["subject_prefix"]) == ("Acme", "acme:")
    assert (by_name["acme"]["subject_label"], by_name["quiet"]["subject_label"]) == ("Acme user", None)
    assert (by_name["quiet"]["display_name"], by_name["quiet"]["subject_prefix"]) == (None, None)
    assert body["membership"] == {
        "name": "acme", "mutable": False, "display_name": "Acme Directory", "subject_prefix": "acme:",
        "about": "About Acme.", "read_only_note": "Ask Acme.",
    }
    quiet = acme.client.get(f"{API}/iam/capabilities", headers=acme.auth("quiet")).json()
    assert quiet["me"]["sign_in"] == {
        "display_name": None, "label": None, "account_url": None,
        "personal_api_keys": False, "connected_accounts": False,
    }


@requires_pg
def test_an_admin_finds_a_members_accounts_under_the_declared_prefix(acme, monkeypatch):
    from eap_run_store.connected_accounts import ConnectedAccountStore

    asked: list[str] = []
    monkeypatch.setattr(ConnectedAccountStore, "connections", lambda self, tenant, subject: asked.append(subject) or [])
    assert acme.client.get(f"{API}/iam/members", headers=acme.auth()).json()["subject_prefix"] == "acme:"
    seen = acme.client.get(f"{API}/iam/members/ada/connections", headers=acme.auth())
    assert seen.status_code == 200, seen.text
    assert asked == ["ada", "acme:ada"]
