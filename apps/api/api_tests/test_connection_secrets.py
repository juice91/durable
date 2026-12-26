"""A connection's secret stays an ordinary secret (docs/secrets.md): it is used directly as before, and may be chosen
for a connection whatever uses it already. Only deleting it, and registering it as an OAuth client's, are refused."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from eap_kb_sources import ConnectionCheck
from eap_kb_sources import check as kb_check
from eap_run_store.kb_sources import ConnectionStore
from eap_run_store.mcp_headers import open_headers
from eap_run_store.secrets import SecretStore
from eap_secrets import load_keyring
from sqlalchemy import text

from .run_helpers import requires_pg
from .test_secret_usages_api import (  # noqa: F401
    AGENT_SPEC,
    API,
    FAKE_VALUE,
    World,
    _env,
    _http,
    _publish,
    _secret,
    _spec,
    _wave1_world,
    _workflow,
    world,
)
from .test_webhooks_p1 import SECRET_VALUE as SECRET
from .test_webhooks_p1 import World as HooksWorld
from .test_webhooks_p1 import body_of, signed
from .test_webhooks_p1 import world as hooks  # noqa: F401 - fixture

pytestmark = requires_pg

CONNECTIONS = f"{API}/settings/connections"


@pytest.fixture(autouse=True)
def _hooks_on(monkeypatch):
    monkeypatch.setenv("EAP_WEBHOOKS_ENABLED", "true")  # read when the app is made, so before `hooks`


def _store(w: Any) -> SecretStore:
    return SecretStore(w.app.state.database_engine, load_keyring())


def _body(name: str, *secrets: str, provider: str = "github", kind: str = "api_token") -> dict[str, Any]:
    keys = ("token",) if kind == "api_token" else ("client_id", "client_secret")
    return {
        "name": name, "kind": kind, "config": {"provider": provider},
        "credential_refs": {key: f"secret:{secret}" for key, secret in zip(keys, secrets)},
    }


def _post(w: World, name: str, *secrets: str, **over: Any):
    return w.client.post(CONNECTIONS, headers=w.h("ann"), json=_body(name, *secrets, **over))


def _connection(w: World, name: str, *secrets: str, **over: Any) -> str:
    r = _post(w, name, *secrets, **over)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _connected(w: World, secret: str = "crm-token", connection: str = "crm") -> str:
    _secret(w, secret)
    return _connection(w, connection, secret)


def _oauth(w: World, secret: str):
    return w.client.put(
        f"{API}/oauth-clients/google", headers=w.h("ann"), json={"client_id": "cid", "client_secret_ref": f"secret:{secret}"}
    )


def _delete_secret(w: World, name: str):
    return w.client.delete(f"{API}/secrets/{name}", headers=w.h("ann"))


# -- direct use ---------------------------------------------------------------------------------------------------


def test_a_connections_secret_is_still_resolved_directly(world: World):
    _connected(world)
    store = _store(world)
    assert store.connections_naming(world.tenant, ["crm-token", "other"]) == {"crm-token": ["crm"]}
    assert store.reserved(world.tenant, ["crm-token"]) == set()
    assert store.resolve(world.tenant, "crm-token") == FAKE_VALUE


def test_a_secret_in_direct_use_can_be_chosen_for_a_connection(hooks: HooksWorld):  # noqa: F811
    """A published workflow step, an MCP header and a webhook trigger name it; all go on working."""
    tenant, headers = hooks.tenant()
    c = hooks.client
    engine = hooks.app.state.database_engine
    secret = "hook-secret"
    hooks.secret(tenant)
    header = {"Authorization": f"Bearer secret:{secret}"}

    def workflow() -> str:
        spec = _spec(_http("post", headers=header))
        spec["input_schema"] = {
            "type": "object", "properties": {"repo": {"type": "string"}, "source": {"type": "string"}}, "required": ["repo"],
        }
        made = c.post(f"{API}/workflows", json={"spec": spec}, headers=headers)
        assert made.status_code == 201, made.text
        published = c.post(f"{API}/workflows/{made.json()['id']}/versions", headers=headers)
        assert published.status_code == 201, published.text
        return made.json()["id"]

    def deliver(trigger: dict[str, Any], repo: str) -> None:
        body = body_of(repo)
        r = hooks.post(trigger["id"], body, signed(body))
        assert r.status_code == 202 and r.json()["status"] != "duplicate", r.text

    def header_value(server: str) -> str:
        with engine.connect() as conn:
            rows = conn.execute(
                text("SELECT header_name, ciphertext, key_id FROM mcp_server_secrets WHERE server_id = :s AND kind = 'header'"),
                {"s": server},
            ).all()
        return open_headers(load_keyring(), _store(hooks), tenant, server, rows).headers["authorization"]

    def mcp_server(name: str) -> str:
        made = c.post(f"{API}/mcp-servers", headers=headers,
                      json={"name": name, "url": "https://example.com/mcp", "headers": header})
        assert made.status_code == 201, made.text
        return made.json()["id"]

    try:
        first = workflow()
        server = mcp_server("tickets")
        trigger = hooks.enable(headers, hooks.create(headers, tenant, first))
        deliver(trigger, "acme/before")

        made = c.post(CONNECTIONS, headers=headers, json=_body("crm", secret))
        assert made.status_code == 201, made.text

        deliver(trigger, "acme/after")
        assert header_value(server) == f"Bearer {SECRET}"
        assert _store(hooks).resolve(tenant, secret) == SECRET
        # And everything can still be made and saved anew.
        workflow()  # publishing one that names it
        assert header_value(mcp_server("more-tickets")) == f"Bearer {SECRET}"
        patched = c.patch(f"{API}/mcp-servers/{server}", headers=headers, json={"headers": header})
        assert patched.status_code == 200, patched.text
        deliver(hooks.enable(headers, hooks.create(headers, tenant, first)), "acme/new-trigger")
    finally:
        with engine.begin() as conn:
            for table in ("settings_connections", "mcp_server_secrets", "mcp_servers"):
                conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant})


def test_an_agent_that_names_it_is_saved_and_published_without_a_warning(world: World):
    _connected(world)
    r = world.client.post(
        f"{API}/agents", headers=world.h("ann"), json={"spec": {**AGENT_SPEC, "name": "Caller", "secrets": ["crm-token"]}}
    )
    assert r.status_code == 201, r.text
    assert [x for x in r.json().get("warnings", []) if x["code"] == "secret_reserved"] == []
    _publish(world, r.json()["id"], "agents")


def test_publishing_a_workflow_that_names_it_grants_the_secret_as_before(world: World, monkeypatch):
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    world.use(world.engine)  # a policy engine that keeps grants
    _connected(world)
    workflow = _workflow(world, _spec(_http("post", headers={"A": "secret:crm-token"})), publish=True)
    held = world.client.get(f"{API}/workflows/{workflow}/access", headers=world.h("ann"))
    assert held.status_code == 200 and "crm-token" in held.text, held.text


def test_a_grant_on_the_connection_does_not_grant_its_secret(world: World, monkeypatch):
    """What the stored grants hold; that a run is then refused: eap_worker's test_connection_secrets_run."""
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    world.use(world.engine)
    connection = _connected(world)
    agent = world.client.post(
        f"{API}/agents", headers=world.h("ann"), json={"spec": {**AGENT_SPEC, "name": "Connected"}}
    ).json()["id"]
    r = world.client.post(
        f"{API}/agents/{agent}/grants", headers=world.h("ann"), json={"kind": "connection", "name": "crm"}
    )
    assert r.status_code == 200, r.text
    held = world.client.get(f"{API}/agents/{agent}/access", headers=world.h("ann"))
    assert [(g["kind"], g["id"]) for g in held.json()["grants"]] == [("connection", connection)], held.text


# -- choosing it for a source connection ---------------------------------------------------------------------------


class _Probe:
    """An adapter whose check reads every secret of the connection, as a provider's does."""

    seen: list[str] = []

    async def check_connection(self, connection, secrets):
        self.seen += [secrets.resolve(ref) for ref in connection.secret_refs.values()]
        return ConnectionCheck(ok=True)


@pytest.mark.parametrize(
    "provider,kind,names",
    [("github", "api_token", ("gh-token",)), ("acme_catalog", "oauth2_client_credentials", ("ti-id", "ti-secret"))],
)
def test_a_source_connection_still_checks(world: World, monkeypatch, provider, kind, names):
    for name in names:
        _secret(world, name)
    connection = _connection(world, "src", *names, provider=provider, kind=kind)
    probe = _Probe()
    probe.seen = []
    monkeypatch.setattr(kb_check, "adapter_for_provider", lambda _: probe)
    r = world.client.post(f"{CONNECTIONS}/{connection}/check", headers=world.h("ann"))
    assert r.status_code == 200 and r.json()["ok"] is True, r.text
    assert probe.seen == [FAKE_VALUE] * len(names)


# -- deleting -----------------------------------------------------------------------------------------------------


def test_deleting_a_connections_secret_is_refused(world: World):
    first = _connected(world)
    second = _connection(world, "crm-two", "crm-token")  # two connections may name one secret
    r = _delete_secret(world, "crm-token")
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "secret_in_use"
    assert sorted(r.json()["connections"], key=lambda c: c["name"]) == [
        {"connection_id": first, "name": "crm"}, {"connection_id": second, "name": "crm-two"},
    ]
    assert "connection `crm`" in r.json()["detail"] and FAKE_VALUE not in r.text
    assert _store(world).resolve(world.tenant, "crm-token") == FAKE_VALUE


def test_after_it_leaves_the_last_connection_it_can_be_deleted(world: World):
    first = _connected(world)
    second = _connection(world, "crm-two", "crm-token")
    assert world.client.delete(f"{CONNECTIONS}/{first}", headers=world.h("ann")).status_code == 204
    assert _delete_secret(world, "crm-token").status_code == 409
    _secret(world, "other")
    moved = world.client.patch(
        f"{CONNECTIONS}/{second}", headers=world.h("ann"), json={"credential_refs": {"token": "secret:other"}}
    )
    assert moved.status_code == 200, moved.text
    assert _delete_secret(world, "crm-token").status_code == 204


def test_another_tenants_connection_protects_nothing_here(world: World):
    _connected(world)
    other = f"t_{uuid.uuid4().hex[:8]}"
    store = _store(world)
    store.put(other, "crm-token", FAKE_VALUE, "test")
    try:
        assert store.connections_naming(other, ["crm-token"]) == {}
        assert store.delete(other, "crm-token") is True
    finally:
        store.delete(other, "crm-token")


# -- OAuth clients ------------------------------------------------------------------------------------------------


def test_an_oauth_client_cannot_take_a_connections_secret(world: World):
    _connected(world)
    r = _oauth(world, "crm-token")
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "secret_in_use"
    assert r.json()["detail"] == "secret `crm-token` is used by connection `crm`; an OAuth client needs a secret of its own"
    assert _store(world).resolve(world.tenant, "crm-token") == FAKE_VALUE


def test_an_oauth_client_already_saved_keeps_saving_with_its_own_reference(world: World):
    _secret(world, "client-key")
    assert _oauth(world, "client-key").status_code == 200
    # A connection written while the client existed (the API refuses it): saving the same reference takes nothing new.
    ConnectionStore(world.app.state.database_engine).create(
        world.tenant, name="crm", kind="api_token", base_url=None, config={"provider": "github"},
        credential_refs={"token": "secret:client-key"}, service="github",
    )
    assert _oauth(world, "client-key").status_code == 200


def test_a_connection_cannot_take_an_oauth_clients_secret(world: World):
    _secret(world, "client-key")
    assert _oauth(world, "client-key").status_code == 200
    assert _store(world).resolve(world.tenant, "client-key") is None
    r = _post(world, "crm", "client-key")
    assert r.status_code == 422 and r.json()["code"] == "secret_reserved", r.text
