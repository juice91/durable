"""The oauthgrant provider on real Postgres: a live token is the backing key's principal; everything else is a 401."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from eap_iam import ACTION_MCP_READ, ACTION_RUN_EXTERNAL, AuthError, RequestView
from eap_oauth_server.tokens import new_access_token, sha256_hex
from eap_run_store import ApiKeyStore, McpOAuthStore
from sqlalchemy import create_engine, text

from eap_iam_oauthgrant.provider import INVALID_TOKEN_DETAIL, OAuthGrantIdentityProvider

DATABASE_URL = os.environ.get("EAP_TEST_DATABASE_URL", "postgresql+psycopg://eap_app:eap_app_password@localhost:54329/eap_app")
NOW = datetime.now(timezone.utc)
ON = {"EAP_MCP_OAUTH_ENABLED": "true"}


@pytest.fixture(scope="module")
def engine():
    eng = create_engine(DATABASE_URL)
    yield eng
    eng.dispose()


class Source:
    configured = True

    def __init__(self, roles=("editor",)):
        self.roles, self.calls, self.fail = roles, 0, False

    async def roles_of(self, tenant_id, subject):
        self.calls += 1
        if self.fail:
            raise RuntimeError("down")
        return frozenset(self.roles)


class World:
    def __init__(self, engine):
        self.engine = engine
        self.oauth, self.keys = McpOAuthStore(engine), ApiKeyStore(engine)
        self.tenant = f"test_tenant_{uuid4().hex[:8]}"
        self.client = self.oauth.create_client(
            name="Chat", redirect_uris=["https://chat.example.test/cb"], auth_method="none", client_secret_hash=None,
            allowed_scopes=["architect"],
        )
        self.grant = self.oauth.create_grant_with_key(
            tenant_id=self.tenant, client_id=self.client.id, subject="zitadel:alice", display_name="Alice",
            scopes=["mcp", "architect"], expires_at=NOW + timedelta(days=90), consent={}, key_store=self.keys,
            key_name="Chat (Alice)",
        )
        self.token = new_access_token()
        self.oauth.issue_tokens(
            tenant_id=self.tenant, grant_id=self.grant.id, resource="https://durable.example.test/api/v1/mcp",
            access_hash=sha256_hex(self.token), access_expires_at=NOW + timedelta(minutes=15),
            refresh_hash=sha256_hex("ert_" + "x" * 43), refresh_expires_at=NOW + timedelta(days=30),
        )

    def provider(self, env=ON, membership=None, clock=lambda: 0.0):
        return OAuthGrantIdentityProvider(self.oauth, self.keys, env, membership, clock=clock)

    def view(self, token=None, action=ACTION_MCP_READ):
        bearer = token or self.token
        return RequestView(headers={"authorization": f"Bearer {bearer}"}, accepts=frozenset({"api_key"}), action=action)

    def close(self):
        with self.engine.begin() as conn:
            for table in ("mcp_oauth_tokens", "mcp_oauth_codes", "mcp_oauth_grants", "api_keys"):
                conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": self.tenant})
            conn.execute(text("DELETE FROM mcp_oauth_clients WHERE id = :c"), {"c": self.client.id})


@pytest.fixture
def world(engine):
    w = World(engine)
    yield w
    w.close()


def authenticate(provider, view):
    return asyncio.run(provider.authenticate(view))


def test_a_live_token_is_the_backing_keys_principal_with_the_grant_facts(world):
    principal = authenticate(world.provider(), world.view())
    assert principal.kind == "api_key" and principal.provider == "oauthgrant"
    assert principal.tenant_id == world.tenant and principal.subject == world.grant.backing_key_id
    assert principal.scopes == frozenset({"mcp", "architect"})
    assert principal.extra["oauth_grant"] == world.grant.id
    assert principal.extra["oauth_client"] == world.client.id
    assert principal.extra["consented_by"] == "zitadel:alice"
    # One owner of "last used": the backing key, and the grant reads it through.
    assert world.keys.get(world.tenant, world.grant.backing_key_id).last_used_at is not None
    assert world.oauth.get_grant(world.tenant, world.grant.id).last_used_at is not None


def test_a_revoked_grant_is_a_401(world):
    world.oauth.revoke_grant(world.tenant, world.grant.id, "alice", None, NOW)
    with pytest.raises(AuthError) as refused:
        authenticate(world.provider(), world.view())
    assert refused.value.status == 401 and refused.value.detail == INVALID_TOKEN_DETAIL


def test_a_revoked_backing_key_is_a_401_at_the_next_request(world):
    world.keys.revoke(world.tenant, world.grant.backing_key_id)
    with pytest.raises(AuthError) as refused:
        authenticate(world.provider(), world.view())
    assert refused.value.status == 401


def test_an_expired_or_unknown_token_is_a_401(world):
    from eap_oauth_server.tokens import new_access_token as other

    with pytest.raises(AuthError):
        authenticate(world.provider(), world.view(token=other()))
    expired = OAuthGrantIdentityProvider(world.oauth, world.keys, ON, None, now=lambda: NOW + timedelta(minutes=16))
    with pytest.raises(AuthError) as refused:
        authenticate(expired, world.view())
    assert refused.value.status == 401


def test_a_disabled_client_is_a_401(world):
    world.oauth.update_client(world.client.id, enabled=False)
    with pytest.raises(AuthError) as refused:
        authenticate(world.provider(), world.view())
    assert refused.value.status == 401


def test_token_is_recognised_only_on_the_control_mount(world):
    assert authenticate(world.provider(), world.view(action=ACTION_RUN_EXTERNAL)) is None
    assert authenticate(world.provider(), world.view(action=None)) is None


def test_a_credential_that_is_not_an_access_token_is_not_this_providers(world):
    assert authenticate(world.provider(), world.view(token="pos_" + "a" * 24 + "_" + "b" * 43)) is None
    assert authenticate(world.provider(), RequestView(headers={}, action=ACTION_MCP_READ)) is None
    basic = RequestView(headers={"authorization": f"Basic {world.token}"}, action=ACTION_MCP_READ)
    assert authenticate(world.provider(), basic) is None


def test_it_recognises_nothing_while_oauth_is_off(world):
    assert authenticate(world.provider(env={"EAP_MCP_OAUTH_ENABLED": "false"}), world.view()) is None
    assert authenticate(world.provider(env={}), world.view()) is None


def test_scopes_are_narrowed_to_the_cap_on_every_request(world, engine):
    keys = world.keys
    manage = keys.create(
        world.tenant, name="m", created_by="alice", scopes=["mcp", "architect", "manage"],
        expires_at=NOW + timedelta(days=1), oauth_grant_id="og_other",
    )
    with engine.begin() as conn:
        conn.execute(text("UPDATE mcp_oauth_grants SET backing_key_id = :k WHERE id = :g"),
                     {"k": manage.record.id, "g": world.grant.id})
    world.oauth.update_client(world.client.id, allowed_scopes=["architect", "manage"])
    wide = {**ON, "EAP_MCP_OAUTH_MAX_SCOPES": "mcp architect manage"}
    assert "manage" in authenticate(world.provider(env=wide), world.view()).scopes
    narrow = {**ON, "EAP_MCP_OAUTH_MAX_SCOPES": "mcp architect"}
    assert authenticate(world.provider(env=narrow), world.view()).scopes == frozenset({"mcp", "architect"})


def test_scopes_are_narrowed_to_what_the_client_may_ask_for_now(world):
    world.oauth.update_client(world.client.id, allowed_scopes=["mcp"])
    assert authenticate(world.provider(), world.view()).scopes == frozenset({"mcp"})
    # `mcp` is how a token passes the door: it stays whether the client lists it or not.
    world.oauth.update_client(world.client.id, allowed_scopes=["architect"])
    assert authenticate(world.provider(), world.view()).scopes == frozenset({"mcp", "architect"})
    # Widening the client widens no connection that exists: the person did not consent to more.
    world.oauth.update_client(world.client.id, allowed_scopes=["architect", "manage"])
    wide = {**ON, "EAP_MCP_OAUTH_MAX_SCOPES": "mcp architect manage"}
    assert authenticate(world.provider(env=wide), world.view()).scopes == frozenset({"mcp", "architect"})


def test_the_person_must_still_be_an_editor_and_roles_are_cached(world):
    source = Source(["editor"])
    now = [0.0]
    provider = world.provider(membership=source, clock=lambda: now[0])
    authenticate(provider, world.view())
    authenticate(provider, world.view())
    assert source.calls == 1
    source.roles = ["viewer"]
    authenticate(provider, world.view())  # cached
    now[0] += 61
    with pytest.raises(AuthError) as refused:
        authenticate(provider, world.view())
    assert refused.value.status == 401
    source.roles = []
    now[0] += 61
    with pytest.raises(AuthError):
        authenticate(provider, world.view())


def test_a_failing_membership_source_fails_closed_with_503(world):
    source = Source()
    source.fail = True
    with pytest.raises(AuthError) as refused:
        authenticate(world.provider(membership=source), world.view())
    assert refused.value.status == 503


def test_a_provider_without_a_source_trusts_the_grant(world):
    assert authenticate(world.provider(membership=None), world.view()) is not None
