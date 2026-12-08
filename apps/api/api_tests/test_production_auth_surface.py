"""`EAP_AUTH_MODE=production` on a host the internet can reach: what answers without a signed-in caller, what the dev
bearer gets, and that a signed-in person manages API keys (docs/iam.md, "Production mode")."""

from __future__ import annotations

import dataclasses
import re
import uuid

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam import AuthError, IdentityChain, Principal
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from eap_api.app import create_app
from eap_api.deps import iam_of

from .conftest import get_auth_header
from .iam_model_engine import ModelServer
from .run_helpers import PG_URL, hard_timeout

pytestmark = pytest.mark.skipif(not (PG_URL or "").startswith("postgresql"), reason="the API needs Postgres")

API = "/api/v1"
KEYS = f"{API}/api-keys"
DOC_PATHS = ("/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc")
ROLES = {"ann": ["admin"], "vic": ["viewer"], "edi": ["editor"]}

# Routes that answer a caller who shows no credential at all, and why that is intended:
#   /healthz                 liveness, a fixed body
#   hooks                    the HMAC signature of the request is the credential (404 while webhooks are off)
#   auth/local               first-run setup and sign-in of the built-in admin (404 without that provider)
#   oauth/callback           a provider's redirect; a single-use state names the attempt
#   internal/*               the worker's own short-lived token, checked by the service
#   external/*               `run` API keys behind their own door (404 while external access is off)
#   mcp-oauth/*, /.well-known/  the OAuth protocol of the MCP endpoint: discovery documents, and a client's own
#                            credentials (a PKCE-bound code, a refresh token, a client secret); registered only while
#                            EAP_MCP_OAUTH_ENABLED is on (docs/mcp-control.md, "Connect an OAuth client")
OWN_CREDENTIAL = (
    f"{API}/hooks/", f"{API}/auth/local", f"{API}/oauth/callback", f"{API}/internal/", f"{API}/external/",
    f"{API}/mcp-oauth/", "/.well-known/",
)


@pytest.fixture(autouse=True)
def _no_hang():
    with hard_timeout(120):
        yield


class SignedIn:
    """A user identity provider that is not the dev bearer: `Bearer person:<tenant>:<name>`."""

    name = "signed-in"
    kinds = frozenset({"user"})

    async def authenticate(self, request) -> Principal | None:
        header = request.header("authorization") or ""
        if not header.startswith("Bearer person:"):
            return None
        parts = header.split(":")
        if len(parts) != 3:
            raise AuthError("Invalid Authorization header format", www_authenticate=False)
        return Principal(tenant_id=parts[1], kind="user", subject=parts[2], provider="zitadel")


@pytest.fixture
def production(monkeypatch):
    """The API started as a production deployment starts it: no dev bearer in the chain."""
    monkeypatch.setenv("EAP_AUTH_MODE", "production")
    monkeypatch.setenv("EAP_IAM_IDENTITY", "zitadel,apikey")
    monkeypatch.setenv("EAP_IAM_POLICY", "openaccess")
    monkeypatch.setenv("EAP_IAM_ALLOW_TRANSITIONAL", "1")
    for name in ("EAP_IAM_MEMBERSHIP", "EAP_ZITADEL_PROJECT_ID", "EAP_ZITADEL_ORG_TENANT_MAP"):
        monkeypatch.delenv(name, raising=False)
    app = create_app(database_url=PG_URL)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:  # even a loopback peer
        yield app, client
    app.state.database_engine.dispose()


def _routes(routes, prefix: str = ""):
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _routes(inner.routes, prefix + route.include_context.prefix)
        else:
            yield prefix + route.path, route


def _guarded_operations(app):
    for path, route in _routes(app.routes):
        if isinstance(route, APIRoute) and path != "/healthz" and not path.startswith(OWN_CREDENTIAL):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                yield method, re.sub(r"\{[^}]+\}", "0" * 32, path)


def test_production_serves_no_docs_or_schema(production):
    _app, client = production
    assert {path: client.get(path).status_code for path in DOC_PATHS} == dict.fromkeys(DOC_PATHS, 404)
    assert client.get("/healthz").json() == {"status": "ok"}


@pytest.mark.parametrize("credential", [None, "Bearer dev:studio:operator"], ids=["none", "dev-bearer"])
def test_every_other_route_refuses_a_caller_it_cannot_identify(production, credential):
    app, client = production
    headers = {} if credential is None else {"Authorization": credential}
    operations = list(_guarded_operations(app))
    assert len(operations) > 100
    answered = {}
    for method, path in operations:
        status = client.request(method, path, headers=headers).status_code
        if status != 401:
            answered[f"{method} {path}"] = status
    assert answered == {}
    assert client.post(f"{API}/mcp", json={}, headers=headers).status_code == 401


def test_the_routes_with_their_own_credential_give_nothing_without_it(production):
    _app, client = production
    some = "0" * 32
    assert client.post(f"{API}/hooks/{some}", content=b"{}").status_code == 404  # webhooks are off by default
    assert client.get(f"{API}/auth/local").status_code == 404  # no built-in admin in this chain
    assert client.get(f"{API}/oauth/callback").status_code == 400
    assert client.post(f"{API}/internal/run-subscriptions/authorization").status_code == 401
    assert client.post(f"{API}/internal/agent-messages/authorization").status_code == 401
    assert client.post(f"{API}/external/mcp", json={}).status_code == 404  # external access is off by default


def test_a_signed_in_admin_manages_api_keys_and_a_viewer_may_not(production):
    app, client = production
    server = ModelServer()
    policy = server.policy()
    policy.roles = {k: frozenset(v) for k, v in ROLES.items()}
    app.state.iam = dataclasses.replace(
        iam_of(app), policy=policy, chain=IdentityChain((SignedIn(), *iam_of(app).chain.providers))
    )
    tenant = f"t{uuid.uuid4().hex[:10]}"

    def person(name: str) -> dict[str, str]:
        return {"Authorization": f"Bearer person:{tenant}:{name}"}

    try:
        created = client.post(KEYS, json={"name": "ci", "scopes": ["mcp", "manage"]}, headers=person("ann"))
        assert created.status_code == 201, created.text
        key_id = created.json()["id"]
        assert [k["id"] for k in client.get(KEYS, headers=person("ann")).json()["items"]] == [key_id]

        for name in ("vic", "edi"):
            assert client.post(KEYS, json={"name": "mine"}, headers=person(name)).status_code == 403
            assert client.get(KEYS, headers=person(name)).json()["items"] == []
            assert client.delete(f"{KEYS}/{key_id}", headers=person(name)).status_code in (403, 404)
        # A key never manages keys, and neither does the dev bearer.
        key = {"Authorization": f"Bearer {created.json()['key']}"}
        assert client.get(KEYS, headers=key).status_code == 401
        assert client.get(KEYS, headers=get_auth_header(tenant, "ann")).status_code == 401

        assert client.delete(f"{KEYS}/{key_id}", headers=person("ann")).status_code == 204
        assert client.get(KEYS, headers=person("ann")).json()["items"][0]["status"] == "revoked"
    finally:
        with app.state.database_engine.begin() as conn:
            delete_tenant_rows(conn, tenant, "api_keys", "audit_log")


def test_mcp_control_names_a_signed_in_person_as_a_user_not_as_the_dev_bearer():
    from eap_api.auth import to_agui_principal
    from eap_api.mcp_control.auth import actor_id
    from eap_iam import EXTRA_DEV_BEARER

    person = Principal(tenant_id="t", kind="user", subject="zitadel:42", provider="zitadel")
    assert actor_id(to_agui_principal(person)) == "user:zitadel:42"
    dev = Principal(tenant_id="t", kind="user", subject="alice", provider="loopback-dev", extra={EXTRA_DEV_BEARER: True})
    assert actor_id(to_agui_principal(dev)) == "dev:alice"
