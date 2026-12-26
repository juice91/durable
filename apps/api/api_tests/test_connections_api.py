"""The connections API (docs/design: service connections, phase 1): services, create and change, test before save,
check, and who uses a connection."""

from __future__ import annotations

import base64
import json
import logging
import uuid
from typing import Any

import httpx2
import pytest
from eap_kb_sources import ConnectionCheck, registry
from eap_kb_sources.check import load_providers
from eap_kb_sources.fake import FakeCatalogAdapter
from eap_kb_sources.providers.github.adapter import GithubRepositoryDocsAdapter
from eap_run_store.kb_sources import ConnectionStore
from eap_secrets.outbound import OutboundPolicy
from sqlalchemy import text

from eap_api.service_deps.connections import get_outbound_policy

from .iam_model_engine import AllowAll
from .run_helpers import requires_pg
from .test_secret_usages_api import (  # noqa: F401
    AGENT_SPEC,
    API,
    FAKE_VALUE,
    Hiding,
    World,
    _agent,
    _draft,
    _env,
    _h,
    _publish,
    _secret,
    _spec,
    _sub,
    _wave1_world,
    _workflow,
    world,
)

pytestmark = requires_pg

CONNECTIONS = f"{API}/settings/connections"
TYPED = "fake-typed-value-never-stored-0001"


class Service(OutboundPolicy):
    """The outbound policy with a mock service behind it: what it received, and what it answers."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[httpx2.Request] = []
        self.status = 200
        self.headers: dict[str, str] = {}
        self.error: Exception | None = None

    def http_client(self, **kwargs: Any) -> httpx2.AsyncClient:
        def handle(request: httpx2.Request) -> httpx2.Response:
            self.requests.append(request)
            logging.getLogger("httpcore2.http11").debug("response headers %r", dict(request.headers))
            if self.error:
                raise self.error
            echo = request.headers.get("authorization", "") + request.headers.get("x-api-key", "")
            return httpx2.Response(self.status, headers={"x-echo": echo, **self.headers}, text=echo)

        return httpx2.AsyncClient(transport=httpx2.MockTransport(handle), **kwargs)


@pytest.fixture
def service(world: World):
    mock = Service()
    world.app.dependency_overrides[get_outbound_policy] = lambda: mock
    yield mock
    world.app.dependency_overrides.pop(get_outbound_policy, None)


def _custom(name: str = "crm", **over: Any) -> dict[str, Any]:
    return {
        "name": name, "service": "custom", "kind": "api_token", "base_url": "https://crm.example.com",
        "config": {"auth": {"in": "header", "name": "X-API-Key"}}, "credential_refs": {"token": "secret:crm-token"},
        **over,
    }


def _post(w: World, body: dict, user: str = "ann"):
    return w.client.post(CONNECTIONS, headers=w.h(user), json=body)


def _made(w: World, body: dict) -> dict:
    r = _post(w, body)
    assert r.status_code == 201, r.text
    return r.json()


def _patch(w: World, cid: str, body: dict, user: str = "ann"):
    return w.client.patch(f"{CONNECTIONS}/{cid}", headers=w.h(user), json=body)


def _delete(w: World, cid: str, user: str = "ann"):
    return w.client.delete(f"{CONNECTIONS}/{cid}", headers=w.h(user))


def _call(step: str, connection: str) -> dict:
    """A workflow step through a connection, as PR E's `http.request` takes it."""
    return {"id": step, "type": "tool", "tool_id": "http.request",
            "input": {"connection": connection, "method": "GET", "path": "/a"}}


def _stored(w: World, spec: dict, *, publish: bool = True) -> str:
    """A workflow that calls through a connection. Written to the store: the step's arguments are PR E's."""
    wid = _workflow(w, _spec(name=spec["name"]))
    if publish:
        _version(w, wid, spec)
    else:
        with w.app.state.database_engine.begin() as conn:
            conn.execute(text("UPDATE workflows SET draft_spec = CAST(:s AS jsonb) WHERE id = :w"),
                         {"s": json.dumps(spec), "w": wid})
    return wid


def _version(w: World, wid: str, spec: dict) -> None:
    """Publish a new version whose stored spec is `spec`."""
    _draft(w, wid, {**_spec(name=spec["name"]), "description": uuid.uuid4().hex})  # publishing needs a change
    _publish(w, wid)
    with w.app.state.database_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE workflow_versions SET spec = CAST(:s AS jsonb) WHERE workflow_id = :w AND version ="
                " (SELECT max(version) FROM workflow_versions WHERE workflow_id = :w)"
            ),
            {"w": wid, "s": json.dumps(spec)},
        )


def _rows(w: World, sql: str) -> list:
    with w.app.state.database_engine.connect() as conn:
        return conn.execute(text(sql), {"t": w.tenant}).all()


# -- the services -------------------------------------------------------------------------------------------------


def test_services_lists_definitions_then_source_providers_then_custom(world: World, adapters):
    items = world.client.get(f"{CONNECTIONS}/services", headers=world.h("ann")).json()["items"]
    ids = [i["id"] for i in items]
    assert ids[0] == "github" and ids[-1] == "custom" and "acme_catalog" in ids and ids.count("github") == 1
    by_id = {i["id"]: i for i in items}
    assert all(set(i) == {"id", "title", "kind", "base_url", "own_base_url", "fields", "settings", "usable_in_steps"}
               for i in items)
    assert by_id["github"] == {
        "id": "github", "title": "GitHub", "kind": "api_token", "base_url": "https://api.github.com",
        "own_base_url": True, "settings": [], "usable_in_steps": True,
        "fields": [{"key": "token", "title": "Access token", "required": False,
                    "help": "https://github.com/settings/tokens"}],
    }
    ti = by_id["acme_catalog"]
    assert ti["kind"] == "oauth2_client_credentials" and ti["usable_in_steps"] is False
    assert ti["settings"] == ["token_url"] and [f["key"] for f in ti["fields"]] == ["client_id", "client_secret"]
    assert by_id["custom"]["kind"] is None and by_id["custom"]["base_url"] is None


# -- create and change --------------------------------------------------------------------------------------------


def test_custom_api_token_and_basic_connections_are_created(world: World):
    made = _made(world, _custom())
    assert made["service"] == "custom" and made["last_used_at"] is None and made["config"]["provider"] == "custom"
    basic = _made(world, _custom(
        "legacy", kind="basic", config={"auth": {"username": "bob"}}, credential_refs={"password": "secret:pw"}))
    assert basic["kind"] == "basic"
    assert _made(world, _custom("open", kind="none", config={}, credential_refs={}))["kind"] == "none"


def test_a_typed_value_in_credential_refs_is_refused_without_echo(world: World):
    r = _post(world, _custom(credential_refs={"token": TYPED}))
    assert r.status_code == 422 and r.json()["code"] == "secret_ref_required" and TYPED not in r.text


@pytest.mark.parametrize("over", [
    {"credential_refs": {}},
    {"credential_refs": {"token": "secret:a", "other": "secret:b"}},
    {"config": {"surprise": 1}},
    {"config": {"auth": {"surprise": 1}}},
    {"config": {"provider": "github"}},
    {"base_url": "http://crm.example.com"},
    {"base_url": None},
    {"kind": "magic"},
    {"kind": None},
    {"kind": "oauth2_client_credentials", "config": {}},  # only a source adapter can use this mode, and custom has none
    {"service": "no-such-service"},
    {"service": "github"},  # its kind matches, the header name is the definition's to say
    {"service": "github", "kind": "basic", "config": {}, "credential_refs": {"password": "secret:a"}},
])
def test_what_cannot_work_is_refused(world: World, over: dict):
    body = _custom(**over)
    if over == {"service": "github"}:
        body["base_url"], body["config"] = None, {"allowed_hosts": ["api.github.com", "evil.example.com"]}
    r = _post(world, body)
    assert r.status_code == 422, r.text
    assert world.client.get(CONNECTIONS, headers=world.h("ann")).json()["items"] == []


def test_a_basic_body_without_a_password_is_refused_for_it(world: World):
    r = _post(world, _custom(kind="basic", config={}, credential_refs={"client_id": "secret:a"}))
    assert r.status_code == 422 and "password" in r.json()["detail"]


def test_allowed_hosts_may_narrow_a_definitions_and_not_widen_them(world: World):
    body = _custom("gh", service="github", base_url=None, credential_refs={},
                   config={"allowed_hosts": ["api.github.com", "evil.example.com"]})
    r = _post(world, body)
    assert r.status_code == 422 and r.json()["code"] == "connection_host_refused"
    assert _made(world, {**body, "config": {"allowed_hosts": ["api.github.com"]}})


def test_a_body_without_service_takes_the_provider_and_a_service_sets_the_provider(world: World):
    old = _made(world, {"name": "old", "kind": "api_token", "config": {"provider": "github"}})
    assert old["service"] == "github" and old["config"] == {"provider": "github"}
    new = _made(world, {"name": "new", "service": "github"})
    assert new["kind"] == "api_token" and new["config"] == {"provider": "github"}


def test_a_connections_service_cannot_be_changed(world: World):
    cid = _made(world, {"name": "gh", "service": "github"})["id"]
    assert _patch(world, cid, {"config": {"provider": "acme_catalog"}}).status_code == 422
    assert _patch(world, cid, {"service": "custom"}).status_code == 422


@pytest.mark.parametrize("body", [
    {"base_url": "https://crm.example.com/%2e%2e"},
    {"config": {"surprise": 1}},
    {"config": {"allowed_hosts": []}},
    {"credential_refs": {}},
])
def test_a_change_is_validated_as_a_create_is(world: World, body: dict):
    made = _made(world, _custom())
    assert _patch(world, made["id"], body).status_code == 422
    assert world.client.get(f"{CONNECTIONS}/{made['id']}", headers=world.h("ann")).json() == made


# -- the two connections in production ----------------------------------------------------------------------------


@pytest.fixture
def adapters(monkeypatch):
    """The adapters of the two connections in production: GitHub's own with a fake check, and a stand-in for the
    catalog provider (a plug-in the public repository does not carry)."""
    checked: list[str] = []

    async def check(self, connection, secrets):
        checked.append(connection.provider)
        for ref in connection.secret_refs.values():
            secrets.resolve(ref)
        return ConnectionCheck(True)

    class Catalog(FakeCatalogAdapter):
        provider = "acme_catalog"
        display_name = "Catalog"
        connection_kind = "oauth2_client_credentials"
        check_connection = check

    load_providers()
    registry.registered()  # discover before the snapshot, so the restore keeps what was found
    before = registry._snapshot()
    registry.register_adapter("product_catalog", "acme_catalog", Catalog)
    monkeypatch.setattr(GithubRepositoryDocsAdapter, "check_connection", check)
    monkeypatch.setenv("EAP_ALLOWED_EMBEDDING_MODELS", "test:*")
    yield checked
    registry._restore(before)


@pytest.mark.parametrize(("provider", "kind", "refs", "source"), [
    ("github", "api_token", {"token": "secret:gh"}, ("repository_docs", {"repository": "example-org/docs", "include": ["**/*.md"]})),
    ("acme_catalog", "oauth2_client_credentials",
     {"client_id": "secret:ti-id", "client_secret": "secret:ti-secret"}, ("product_catalog", {})),
])
def test_a_production_row_checks_saves_again_and_takes_a_source(world: World, adapters, provider, kind, refs, source):
    for ref in refs.values():
        _secret(world, ref.removeprefix("secret:"))
    engine = world.app.state.database_engine
    cid = ConnectionStore(engine).create(
        world.tenant, name="prod", kind=kind, base_url=None, config={"provider": provider}, credential_refs=refs,
        service=provider,
    ).id
    r = world.client.post(f"{CONNECTIONS}/{cid}/check", headers=world.h("ann"))
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["status"] is None, r.text
    assert adapters == [provider]
    # Today's Studio: name, config and references, no service.
    r = _patch(world, cid, {"name": "prod", "config": {"provider": provider}, "credential_refs": refs})
    assert r.status_code == 200, r.text
    assert r.json()["service"] == provider and r.json()["base_url"] is None
    kb = world.client.post(f"{API}/knowledge-bases", headers=world.h("ann"),
                           json={"name": "docs", "embedding_model": "test:hash"}).json()["id"]
    r = world.client.post(f"{API}/knowledge-bases/{kb}/sources", headers=world.h("ann"), json={
        "connection_id": cid, "name": "s", "kind": source[0], "provider": provider, "config": source[1],
    })
    assert r.status_code == 201, r.text
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM knowledge_bases WHERE tenant_id = :t"), {"t": world.tenant})


def test_a_source_on_a_connection_of_another_service_or_kind_is_refused(world: World, adapters):
    other = _made(world, _custom())["id"]
    wrong_kind = ConnectionStore(world.app.state.database_engine).create(
        world.tenant, name="ti", kind="api_token", base_url=None, config={"provider": "acme_catalog"},
        credential_refs={}, service="acme_catalog",
    ).id
    kb = world.client.post(f"{API}/knowledge-bases", headers=world.h("ann"),
                           json={"name": "docs", "embedding_model": "test:hash"}).json()["id"]
    for cid in (other, wrong_kind):
        r = world.client.post(f"{API}/knowledge-bases/{kb}/sources", headers=world.h("ann"), json={
            "connection_id": cid, "name": "s", "kind": "product_catalog", "provider": "acme_catalog", "config": {},
        })
        assert r.status_code == 422 and r.json()["code"] == "connection_service_mismatch", r.text
    with world.app.state.database_engine.begin() as conn:
        conn.execute(text("DELETE FROM knowledge_bases WHERE tenant_id = :t"), {"t": world.tenant})


# -- who uses it --------------------------------------------------------------------------------------------------


def _refused_in_use(w: World, cid: str, *users: tuple[str, str]) -> None:
    for r in (_patch(w, cid, {"name": "renamed"}), _delete(w, cid)):
        assert r.status_code == 409 and r.json()["code"] == "connection_in_use", r.text
        assert sorted((u["kind"], u["id"]) for u in r.json()["errors"]) == sorted(users), r.text
        assert all(set(u) == {"kind", "id", "name"} for u in r.json()["errors"])


def test_a_live_workflow_agent_and_source_block_rename_and_delete(world: World, adapters):
    cid = _made(world, {"name": "gh", "service": "github"})["id"]
    workflow = _stored(world, _spec(_call("get", "gh"), name="Caller"))
    agent = _agent(world, connections=["gh"])
    _publish(world, agent, "agents")
    kb = world.client.post(f"{API}/knowledge-bases", headers=world.h("ann"),
                           json={"name": "docs", "embedding_model": "test:hash"}).json()["id"]
    source = world.client.post(f"{API}/knowledge-bases/{kb}/sources", headers=world.h("ann"), json={
        "connection_id": cid, "name": "s", "kind": "repository_docs", "provider": "github",
        "config": {"repository": "example-org/docs", "include": ["**/*.md"]},
    }).json()["id"]
    _refused_in_use(world, cid, ("workflow", workflow), ("agent", agent), ("knowledge_source", source))
    # Other changes are not held up.
    assert _patch(world, cid, {"enabled": False}).status_code == 200
    with world.app.state.database_engine.begin() as conn:
        conn.execute(text("DELETE FROM knowledge_bases WHERE tenant_id = :t"), {"t": world.tenant})


def test_a_draft_an_old_version_and_an_archived_definition_do_not_block(world: World):
    cid = _made(world, {"name": "gh", "service": "github"})["id"]
    _stored(world, _spec(_call("get", "gh"), name="Draft"), publish=False)
    moved = _stored(world, _spec(_call("get", "gh"), name="Moved"))
    _version(world, moved, _spec(name="Moved"))
    gone = _stored(world, _spec(_call("get", "gh"), name="Gone"))
    with world.app.state.database_engine.begin() as conn:
        conn.execute(text("UPDATE workflows SET archived = true WHERE id = :w"), {"w": gone})
    assert _patch(world, cid, {"name": "renamed"}).status_code == 200
    assert _delete(world, cid).status_code == 204


def _moved_on(w: World) -> str:
    """Version 1 calls through `gh`; version 2, the latest, does not."""
    workflow = _stored(w, _spec(_call("get", "gh"), name="Moved"))
    _version(w, workflow, _spec(name="Moved"))
    return workflow


def test_the_version_a_webhook_trigger_pins_blocks_disabled_or_not(world: World):
    cid = _made(world, {"name": "gh", "service": "github"})["id"]
    workflow = _moved_on(world)
    _secret(world, "hook-key")
    trigger = world.client.post(f"{API}/webhook-triggers", headers=world.h("ann"), json={
        "name": "push", "workflow_id": workflow, "version": 1, "preset": "github", "secrets": ["secret:hook-key"],
        "actions": {"start": {"payload_schema": {"type": "object"}, "input_map": {}}},
    })
    assert trigger.status_code == 201 and trigger.json()["status"] == "disabled", trigger.text
    _refused_in_use(world, cid, ("workflow", workflow))
    assert world.client.post(
        f"{API}/webhook-triggers/{trigger.json()['id']}/archive", headers=world.h("ann")).status_code == 200
    assert _delete(world, cid).status_code == 204


def test_the_version_an_export_pins_blocks_disabled_or_not(world: World):
    cid = _made(world, {"name": "gh", "service": "github"})["id"]
    workflow = _moved_on(world)
    export = world.client.post(f"{API}/agent-access/exports", headers=world.h("ann"), json={
        "name": "moved", "title": "Moved", "workflow_id": workflow, "version": 1, "protocols": ["mcp"],
    })
    assert export.status_code == 201 and export.json()["enabled"] is False, export.text
    _refused_in_use(world, cid, ("workflow", workflow))
    with world.app.state.database_engine.begin() as conn:  # the fixture's cleanup does not know this table
        conn.execute(text("DELETE FROM workflow_exports WHERE tenant_id = :t"), {"t": world.tenant})


def test_what_a_pinned_old_version_pins_blocks_too(world: World):
    cid = _made(world, {"name": "gh", "service": "github"})["id"]
    child = _stored(world, _spec(_call("get", "gh"), name="Child"))
    parent = _workflow(world, _spec(_sub("run_child", child, 1), name="Parent"), publish=True)
    _version(world, child, _spec(name="Child"))
    assert parent
    _refused_in_use(world, cid, ("workflow", child))


class Recorder(AllowAll):
    def __init__(self) -> None:
        super().__init__()
        self.unregistered: list[tuple[str, str]] = []

    async def unregister_resource(self, resource) -> None:
        self.unregistered.append((resource.kind, str(resource.id)))


def test_deleting_a_connection_removes_its_grants(world: World):
    cid = _made(world, {"name": "gh", "service": "github"})["id"]
    engine = Recorder()
    world.use(engine)
    assert _delete(world, cid).status_code == 204
    assert engine.unregistered == [("connection", cid)]


def test_the_list_names_the_users_a_caller_may_read_and_unused_is_the_tenants_truth(world: World):
    cid = _made(world, {"name": "gh", "service": "github"})["id"]
    idle = _made(world, {"name": "idle", "service": "github"})["id"]
    shown = _stored(world, _spec(_call("get", "gh"), name="Shown"))
    hidden = _stored(world, _spec(_call("get", "gh"), name="Hidden"))

    def listed(user: str = "ann") -> dict:
        r = world.client.get(f"{CONNECTIONS}?usages=true", headers=world.h(user))
        assert r.status_code == 200, r.text
        return {c["id"]: c for c in r.json()["items"]}

    assert [u["id"] for u in listed()[cid]["used_by"]] == [hidden, shown]
    assert listed()[idle]["used_by"] == [] and listed()[idle]["unused"] is True
    assert "used_by" not in world.client.get(CONNECTIONS, headers=world.h("ann")).json()["items"][0]

    world.use(Hiding({("workflow", hidden), ("workflow", shown)}, refused={"manage_connections"}))
    body = listed()
    assert body[cid]["used_by"] == [] and body[cid]["unused"] is False
    assert "Hidden" not in json.dumps(body) and hidden not in json.dumps(body)


def test_a_viewer_lists_and_may_not_test_create_change_check_or_delete(world: World, service: Service):
    cid = _made(world, _custom())["id"]
    world.use(Hiding(refused={"manage_connections"}))
    h = world.h("ann")
    assert world.client.get(CONNECTIONS, headers=h).status_code == 200
    assert world.client.get(f"{CONNECTIONS}/services", headers=h).status_code == 200
    for r in (
        _post(world, _custom("two")), _patch(world, cid, {"enabled": False}), _delete(world, cid),
        world.client.post(f"{CONNECTIONS}/{cid}/check", headers=h),
        world.client.post(f"{CONNECTIONS}/test", headers=h, json=_test_body()),
    ):
        assert r.status_code == 403, r.text
    assert service.requests == []


# -- test before save ---------------------------------------------------------------------------------------------


def _test_body(**over: Any) -> dict[str, Any]:
    body = _custom(**{"credential_refs": {}, "values": {"token": TYPED}, **over})
    del body["name"]
    return body


def _test(w: World, **over: Any):
    return w.client.post(f"{CONNECTIONS}/test", headers=w.h("ann"), json=_test_body(**over))


def _nothing_kept(w: World, caplog, *responses) -> None:
    assert TYPED not in caplog.text
    assert not any(TYPED in repr(vars(record)) for record in caplog.records)
    assert all(TYPED not in r.text and TYPED not in str(r.headers) for r in responses)
    assert _rows(w, "SELECT 1 FROM settings_connections WHERE tenant_id = :t") == []
    assert _rows(w, "SELECT 1 FROM tenant_secrets WHERE tenant_id = :t AND name <> 'stored'") == []
    audit = _rows(w, "SELECT row_to_json(a)::text FROM audit_log a WHERE tenant_id = :t")
    assert audit and TYPED not in str(audit)


def test_a_typed_value_reaches_the_service_and_nothing_else(world: World, service: Service, caplog):
    caplog.set_level(logging.DEBUG)
    r = _test(world)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "status": 200, "error_code": None}
    (sent,) = service.requests
    assert sent.headers["x-api-key"] == TYPED and str(sent.url) == "https://crm.example.com/" and sent.method == "GET"
    _nothing_kept(world, caplog, r)


@pytest.mark.parametrize(("status", "code"), [
    (401, "connection_auth_failed"), (403, "connection_auth_failed"), (400, "connection_test_failed"),
    (500, "connection_test_failed"), (302, "connection_test_failed"),
])
def test_an_answer_that_is_not_success(world: World, service: Service, caplog, status, code):
    caplog.set_level(logging.DEBUG)
    service.status, service.headers = status, {"location": "https://other.example.com/"}
    r = _test(world)
    assert r.json() == {"ok": False, "status": status, "error_code": code}
    assert len(service.requests) == 1  # a redirect is not followed
    _nothing_kept(world, caplog, r)


def test_no_answer_and_an_error_that_quotes_the_value(world: World, service: Service, caplog):
    caplog.set_level(logging.DEBUG)
    service.error = httpx2.ConnectError(f"could not send {TYPED}")
    r = _test(world)
    assert r.json() == {"ok": False, "status": None, "error_code": "connection_unreachable"}
    _nothing_kept(world, caplog, r)


@pytest.mark.parametrize("over", [
    {"values": {"token": TYPED}, "credential_refs": {"token": "secret:stored"}},
    {"values": {"other": TYPED}},
    {"values": {"token": [TYPED]}},
    {"values": TYPED},
    {"values": {"token": TYPED}, "config": {"surprise": TYPED}},
    {"values": {"token": TYPED}, "config": {"auth": {"name": "bad header"}}},
    {"values": {"token": TYPED}, "kind": "oauth2_client_credentials"},
])
def test_a_refused_test_sends_and_echoes_nothing(world: World, service: Service, caplog, over):
    caplog.set_level(logging.DEBUG)
    r = _test(world, **over)
    assert r.status_code == 422, r.text
    assert service.requests == [] and TYPED not in r.text and TYPED not in caplog.text


def test_a_private_address_is_not_reached(world: World, caplog):
    caplog.set_level(logging.DEBUG)
    r = _test(world, base_url="https://127.0.0.1")
    assert r.json() == {"ok": False, "status": None, "error_code": "connection_host_refused"}
    _nothing_kept(world, caplog, r)


def test_stored_references_and_typed_values_together(world: World, service: Service):
    _secret(world, "stored")
    body = {"kind": "basic", "config": {"auth": {"username": "bob"}}, "values": {}}
    r = _test(world, **body, credential_refs={"password": "secret:stored"})
    assert r.json()["ok"] is True, r.text
    want = base64.b64encode(f"bob:{FAKE_VALUE}".encode()).decode()
    assert service.requests[-1].headers["authorization"] == f"Basic {want}"
    assert FAKE_VALUE not in r.text
    r = _test(world, **body, credential_refs={"password": "secret:absent"})
    assert r.json() == {"ok": False, "status": None, "error_code": "secret_missing"}


def test_an_oauth_clients_secret_is_not_sent(world: World, service: Service):
    _secret(world, "stored")
    assert world.client.put(f"{API}/oauth-clients/google", headers=world.h("ann"),
                            json={"client_id": "cid", "client_secret_ref": "secret:stored"}).status_code == 200
    r = _test(world, credential_refs={"token": "secret:stored"}, values={})
    assert r.status_code == 422 and r.json()["code"] == "secret_reserved" and service.requests == []


# -- check --------------------------------------------------------------------------------------------------------


def test_check_of_a_connection_without_an_adapter_probes_it(world: World, service: Service):
    _secret(world, "crm-token")
    cid = _made(world, _custom(config={"test": {"method": "HEAD", "path": "/me?x=1"},
                                       "auth": {"in": "query", "name": "api_key"}}))["id"]
    r = world.client.post(f"{CONNECTIONS}/{cid}/check", headers=world.h("ann"))
    assert r.json()["ok"] is True and r.json()["status"] == 200 and r.json()["error_code"] is None, r.text
    sent = service.requests[-1]
    assert sent.method == "HEAD" and dict(sent.url.params) == {"x": "1", "api_key": FAKE_VALUE}
    assert FAKE_VALUE not in r.text
    service.status = 401
    r = world.client.post(f"{CONNECTIONS}/{cid}/check", headers=world.h("ann"))
    assert r.json()["ok"] is False and r.json()["error_code"] == "connection_auth_failed" and r.json()["status"] == 401
    stored = world.client.get(f"{CONNECTIONS}/{cid}", headers=world.h("ann")).json()
    assert stored["last_status"] == "error" and stored["last_error_code"] == "connection_auth_failed"


def test_two_tenants(world: World):
    other = f"t{uuid.uuid4().hex[:10]}"
    world.tenants.append(other)
    _made(world, {"name": "gh", "service": "github"})
    r = world.client.get(f"{CONNECTIONS}?usages=true", headers=_h(other))
    assert r.json() == {"items": []}
