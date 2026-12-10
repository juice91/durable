"""Signed-in users on AG-UI are their own principal kind: the draft, a model override and another resource need `edit` on
the target; running a published version needs only `run`. The loopback dev bearer and API keys are as before. The user
tokens are real ZITADEL-style JWTs checked against a JWKS fake."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from eap_iam import Decision, Principal, ResourceRef
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import text

import eap_iam_zitadel
from eap_api.auth import to_agui_principal
from eap_api.deps import iam_of
from eap_api.mcp_control.auth import has_manage

from .conftest import get_auth_header
from .iam_model_engine import AllowAll
from .run_helpers import requires_pg
from .test_agui6_agent_endpoints import (  # noqa: F401 - fixtures
    ag,
    agui_settings,
    body,
    post,
    runs_of,
    tenant,
    user,
    worker,
)
from .test_workflow_runs_api import publish_demo

ISSUER, PROJECT, ORG = "https://auth.example.test", "proj-agui", "org-agui"
ME = "zitadel:user-1"
SPEC: dict[str, Any] = {
    "spec_version": 1, "name": "Helper", "instructions": "Help.", "model": {"provider": "test", "name": "echo"},
    "tools": [], "model_settings": {}, "context_fields": [{"name": "items", "type": "integer"}],
}
OTHER_MODEL = {"provider": "test", "name": "other"}


class NoEdit(AllowAll):
    """Every action but `edit`: someone who may read and run, and may not change definitions."""

    async def check(self, principal: Principal, action: str, resource: ResourceRef) -> Decision:
        return Decision(allowed=action != "edit", reason="test")

    async def check_many(self, principal: Principal, action: str, resources: Sequence[ResourceRef]) -> dict[str, Decision]:
        return {str(r.id): await self.check(principal, action, r) for r in resources}


@pytest.fixture
def signed_in(monkeypatch, request):
    """The AG-UI app of `ag` with ZITADEL tokens beside API keys and the loopback dev bearer."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwks = {"keys": [{**json.loads(RSAAlgorithm.to_jwk(key.public_key())), "kid": "k1", "alg": "RS256", "use": "sig"}]}
    monkeypatch.setattr(eap_iam_zitadel, "fetch_jwks", lambda url, host=None: jwks)
    tenant_id = f"t{uuid.uuid4().hex[:10]}"
    monkeypatch.setenv("EAP_IAM_IDENTITY", "zitadel,apikey,devloopback")
    monkeypatch.setenv("EAP_ZITADEL_ISSUER", ISSUER)
    monkeypatch.setenv("EAP_ZITADEL_PROJECT_ID", PROJECT)
    monkeypatch.setenv("EAP_ZITADEL_ORG_TENANT_MAP", f"{ORG}={tenant_id}")
    client, app = request.getfixturevalue("ag")
    app.state.test_tenants.append(tenant_id)
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": ISSUER, "aud": [PROJECT], "sub": "user-1", "email": "user@example.test", "exp": now + 600, "iat": now,
            "urn:zitadel:iam:user:resourceowner:id": ORG,
            "urn:zitadel:iam:org:project:roles": {"editor": {ORG: "x"}},
        },
        key, algorithm="RS256", headers={"kid": "k1"},
    )
    dev = get_auth_header(tenant_id, "alice")
    # Definitions are made while everything is allowed; each test then chooses the policy.
    agent = client.post("/api/v1/agents", json={"spec": SPEC}, headers=dev)
    assert agent.status_code == 201, agent.text
    agent_id = agent.json()["id"]
    assert client.post(f"/api/v1/agents/{agent_id}/versions", headers=dev).status_code == 201
    workflow_id = publish_demo(client, dev)

    def use(engine: Any) -> None:
        import dataclasses

        app.state.iam = dataclasses.replace(iam_of(app), policy=engine)

    return SimpleNamespace(
        client=client, app=app, tenant=tenant_id, agent=agent_id, workflow=workflow_id, dev=dev,
        me={"Authorization": f"Bearer {token}"}, use=use,
    )


def run(w: SimpleNamespace, options: dict[str, Any], headers: dict[str, str] | None = None, thread: str = "t1"):
    payload = body(thread, "r1", user("u1", "hello"), forwardedProps={"pydanticos": options})
    return post(w.client, w.agent, payload, headers or w.me)


def resource_of(w: SimpleNamespace) -> list[str | None]:
    with w.app.state.database_engine.connect() as conn:
        return list(conn.execute(
            text("SELECT resource_id FROM conversations WHERE tenant_id = :t"), {"t": w.tenant}
        ).scalars())


NEEDS_EDIT = [
    ({"version": "draft"}, "draft_not_allowed"),
    ({"model": OTHER_MODEL}, "model_override_not_allowed"),
    ({"modelSettings": {"temperature": 0.5}}, "model_settings_override_not_allowed"),
    ({"resourceId": "zitadel:someone-else"}, "resource_not_allowed"),
    ({"resourceId": "alice"}, "resource_not_allowed"),
]


@requires_pg
@pytest.mark.parametrize(("options", "code"), NEEDS_EDIT)
def test_a_user_without_edit_gets_403_and_nothing_is_recorded(signed_in, options, code):
    signed_in.use(NoEdit())
    status, error, _ = run(signed_in, options)
    assert status == 403, error
    assert error["detail"][0]["type"] == code
    assert runs_of(signed_in.app, signed_in.tenant) == [] and resource_of(signed_in) == []


@requires_pg
@pytest.mark.parametrize("options", [{}, {"resourceId": ME}, {"requestContext": {"items": 3}}])
def test_a_user_without_edit_runs_the_published_version_on_their_own_resource(signed_in, options):
    signed_in.use(NoEdit())
    status, error, _ = run(signed_in, options)
    assert status == 200, error
    assert resource_of(signed_in) == [ME]


@requires_pg
@pytest.mark.parametrize(
    "options",
    [{"version": "draft"}, {"model": OTHER_MODEL}, {"modelSettings": {"temperature": 0.5}}, {"resourceId": "end-user-7"}],
)
def test_a_user_with_edit_may_use_the_option(signed_in, options):
    signed_in.use(AllowAll())
    status, error, _ = run(signed_in, options)
    assert status == 200, error
    assert len(runs_of(signed_in.app, signed_in.tenant)) == 1


@requires_pg
def test_a_user_without_edit_appends_on_their_own_resource_only(signed_in):
    """`POST .../threads/{id}/messages` chooses the resource as a run does."""
    signed_in.use(NoEdit())
    url = f"/api/v1/ag-ui/agents/{signed_in.agent}/threads/t1/messages"
    payload = {"appendId": "a1", "source": "voice", "messages": [{"id": "m1", "role": "user", "content": "hello"}]}
    refused = signed_in.client.post(url, json={**payload, "resourceId": "zitadel:someone-else"}, headers=signed_in.me)
    assert refused.status_code == 403 and refused.json()["detail"][0]["type"] == "resource_not_allowed", refused.text
    assert runs_of(signed_in.app, signed_in.tenant) == [] and resource_of(signed_in) == []
    added = signed_in.client.post(url, json=payload, headers=signed_in.me)
    assert added.status_code == 201, added.text
    assert resource_of(signed_in) == [ME]


@requires_pg
def test_request_context_of_a_user_is_validated_against_the_context_fields(signed_in):
    signed_in.use(NoEdit())
    for context in ({"items": "three"}, {"unknown": 1}):
        status, error, _ = run(signed_in, {"requestContext": context})
        assert status == 422, error
    assert runs_of(signed_in.app, signed_in.tenant) == []


@requires_pg
@pytest.mark.parametrize(("options", "code"), NEEDS_EDIT)
def test_a_workflow_run_of_a_user_without_edit_refuses_the_option(signed_in, options, code):
    signed_in.use(NoEdit())
    payload = body("w1", "r1", forwardedProps={"pydanticos": {"input": {"q": "x"}, **options}})
    r = signed_in.client.post(f"/api/v1/ag-ui/workflows/{signed_in.workflow}", json=payload, headers=signed_in.me)
    assert r.status_code == 403, r.text
    assert r.json()["detail"][0]["type"] == code
    assert runs_of(signed_in.app, signed_in.tenant) == []


@requires_pg
@pytest.mark.parametrize("options", [{"version": "draft"}, {"model": OTHER_MODEL}])
def test_a_workflow_still_takes_no_draft_or_model_from_a_user_with_edit(signed_in, options):
    signed_in.use(AllowAll())
    payload = body("w1", "r1", forwardedProps={"pydanticos": {"input": {"q": "x"}, **options}})
    r = signed_in.client.post(f"/api/v1/ag-ui/workflows/{signed_in.workflow}", json=payload, headers=signed_in.me)
    assert r.status_code == 422 and r.json()["detail"][0]["type"] == "run_option_unsupported", r.text


@requires_pg
@pytest.mark.parametrize(
    "options", [{"version": "draft"}, {"model": OTHER_MODEL}, {"resourceId": "zitadel:someone-else"}]
)
def test_the_loopback_dev_bearer_is_unchanged(signed_in, options):
    signed_in.use(NoEdit())
    with TestClient(signed_in.app, client=("127.0.0.1", 40000)) as local:
        signed_in.client = local
        status, error, _ = run(signed_in, options, headers=signed_in.dev)
    assert status == 200, error


@pytest.mark.parametrize("provider", ["zitadel", "cf-access", "localadmin", "some-future-provider"])
def test_a_signed_in_user_is_not_the_dev_principal(provider):
    principal = to_agui_principal(Principal(tenant_id="t", kind="user", subject="s-1", provider=provider))
    assert principal.kind == "user"
    assert not principal.may_run_drafts and not principal.may_override_model
    assert principal.default_resource_id == "s-1" and principal.is_unrestricted
    assert has_manage(principal)  # the MCP control endpoint decides a person's calls in the policy engine, as before
