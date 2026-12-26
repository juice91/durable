"""Where a secret is used (docs/secrets.md): every kind of reference the platform stores, the unused flag, the
reverse view of an agent or workflow, tenant isolation, and that a caller sees only what it may read."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam import All, Decision, Except, Only
from eap_run_store.kb_sources import ConnectionStore
from eap_secrets import KEY_ENV, generate_key
from sqlalchemy import text

from .iam_model_engine import AllowAll
from .mcp_runtime_helpers import BASE as MCP_BASE
from .mcp_runtime_helpers import make_entry, runtime_world  # noqa: F401
from .run_helpers import requires_pg
from .test_iam_p2b_wave1 import API, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401
from .test_workflow_runs_api import AGENT_SPEC

pytestmark = requires_pg

FAKE_VALUE = "fake-not-a-real-credential-0001"
TABLES = (
    "webhook_trigger_events", "webhook_triggers", "integration_oauth_clients", "settings_connections", "tenant_secrets",
    "mcp_server_secrets", "mcp_servers", "audit_log",
)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(KEY_ENV, generate_key())
    monkeypatch.setenv("EAP_WEBHOOK_BASE_URL", "https://hooks.example.test")


@pytest.fixture
def world(_wave1_world):  # noqa: F811
    w = _wave1_world
    w.use(AllowAll())
    tenants = [w.tenant]
    w.tenants = tenants
    yield w
    with w.app.state.database_engine.begin() as conn:
        for tenant in tenants:
            delete_tenant_rows(conn, tenant, *TABLES)
            if tenant != w.tenant:
                delete_tenant_rows(conn, tenant, "workflow_versions", "workflows")


class Hiding(AllowAll):
    """Allows everything except reading the resources named in `hidden` (and the tenant actions in `refused`)."""

    def __init__(self, hidden: set[tuple[str, str]] = frozenset(), refused: set[str] = frozenset()) -> None:
        super().__init__()
        self.hidden, self.refused = set(hidden), set(refused)

    async def check(self, principal, action, resource) -> Decision:
        denied = (resource.kind, str(resource.id)) in self.hidden or (resource.kind == "tenant" and action in self.refused)
        return Decision(allowed=not denied, reason="test")

    async def filter_ids(self, principal, action: str, kind: str, candidate_ids: Sequence[str] | None = None):
        ids = tuple(i for k, i in self.hidden if k == kind)
        return Except(ids) if ids else All()


def _secret(w: World, name: str, user: str = "ann", tenant: str | None = None) -> None:
    r = w.client.put(f"{API}/secrets/{name}", json={"value": FAKE_VALUE}, headers=w.h(user) if tenant is None else _h(tenant))
    assert r.status_code == 200, r.text


def _h(tenant: str, user: str = "ann"):
    from .conftest import get_auth_header

    return get_auth_header(tenant, user)


def _http(step: str, **args) -> dict:
    return {"id": step, "type": "tool", "tool_id": "http.request", "input": {"method": "POST", "url": "https://example.com/x", **args}}


def _spec(*steps: dict, name: str | None = None) -> dict:
    steps = steps or ({"id": "a", "type": "tool", "tool_id": "clock.now", "input": {}},)
    steps = tuple({**s, "next": after["id"]} for s, after in zip(steps, steps[1:])) + (steps[-1],)
    return {"name": name or f"W{uuid.uuid4().hex[:6]}", "input_schema": {"type": "object"}, "start": steps[0]["id"], "steps": list(steps)}


def _workflow(w: World, spec: dict, *, publish: bool = False) -> str:
    r = w.client.post(f"{API}/workflows", json={"spec": spec}, headers=w.h("ann"))
    assert r.status_code == 201, r.text
    wid = r.json()["id"]
    if publish:
        _publish(w, wid)
    return wid


def _publish(w: World, wid: str, kind: str = "workflows") -> None:
    r = w.client.post(f"{API}/{kind}/{wid}/versions", headers=w.h("ann"))
    assert r.status_code == 201, r.text


def _draft(w: World, wid: str, spec: dict) -> None:
    r = w.client.patch(f"{API}/workflows/{wid}", json={"spec": spec}, headers=w.h("ann"))
    assert r.status_code == 200, r.text


def _sub(step: str, wid: str, version: int | None = None) -> dict:
    return {"id": step, "type": "workflow", "workflow_id": wid, "version": version, "input": {}}


def _agent(w: World, **extra) -> str:
    r = w.client.post(f"{API}/agents", json={"spec": {**AGENT_SPEC, "name": f"A{uuid.uuid4().hex[:6]}", **extra}}, headers=w.h("ann"))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _usages(w: World, name: str, user: str = "ann") -> dict:
    r = w.client.get(f"{API}/secrets/{name}/usages", headers=w.h(user))
    assert r.status_code == 200, r.text
    assert FAKE_VALUE not in r.text
    return r.json()


def _by_id(body: dict) -> dict[str, dict]:
    return {u["id"]: u for u in body["usages"]}


def test_a_secret_nothing_names_is_unused(world: World):
    _secret(world, "lonely")
    _secret(world, "token")
    _workflow(world, _spec(_http("post", headers={"Authorization": "secret:token"})))
    assert _usages(world, "lonely") == {"name": "lonely", "unused": True, "incomplete": False, "usages": []}
    assert _usages(world, "token")["unused"] is False


def test_a_workflows_draft_and_published_versions_are_listed_with_their_numbers(world: World):
    _secret(world, "token")
    _secret(world, "other")
    wid = _workflow(world, _spec(_http("post", headers={"Authorization": "Bearer secret:token"}), name="Poster"), publish=True)
    _draft(world, wid, _spec(_http("post", json={"auth": {"key": "secret:token"}}), name="Poster"))
    _publish(world, wid)  # v2 uses it in the body
    _draft(world, wid, _spec(_http("post", body="secret:other"), name="Poster"))  # the draft moved on
    (use,) = _usages(world, "token")["usages"]
    assert use == {
        "kind": "workflow", "id": wid, "name": "Poster", "archived": False, "draft": False, "versions": [1, 2],
        "latest_version": 2, "via": [],
    }
    (use,) = _usages(world, "other")["usages"]
    assert use["draft"] is True and use["versions"] == [] and use["latest_version"] == 2


def test_references_in_nested_steps_and_query_are_found(world: World):
    _secret(world, "deep")
    _secret(world, "q")
    loop = {
        "id": "each", "type": "foreach", "items": {"$literal": [1]}, "step": _http("inner", headers={"X-Key": "secret:deep"}),
    }
    wid = _workflow(world, _spec(_http("post", query={"key": "secret:q"})))
    with world.app.state.database_engine.begin() as conn:  # a nested step, whatever the container's shape
        conn.execute(text("UPDATE workflows SET draft_spec = jsonb_set(draft_spec, '{steps,1}', CAST(:s AS jsonb)) WHERE id = :w"),
                     {"s": json.dumps(loop), "w": wid})
    assert [u["id"] for u in _usages(world, "deep")["usages"]] == [wid]
    assert [u["id"] for u in _usages(world, "q")["usages"]] == [wid]


def test_prose_that_mentions_a_secret_is_not_a_use(world: World):
    _secret(world, "token")
    _agent(world, instructions="Never print secret:token.")
    _workflow(world, {**_spec(), "description": "uses secret:token"})
    assert _usages(world, "token")["unused"] is True


def test_a_longer_name_is_not_the_shorter_one(world: World):
    _secret(world, "token")
    _workflow(world, _spec(_http("post", headers={"Authorization": "secret:token-two"})))
    assert _usages(world, "token")["unused"] is True


def test_a_parent_workflow_uses_what_its_sub_workflows_use(world: World):
    _secret(world, "child-key")
    child = _workflow(world, _spec(_http("post", headers={"A": "secret:child-key"}), name="Child"), publish=True)
    middle = _workflow(world, _spec(_sub("run_child", child), name="Middle"), publish=True)
    top = _workflow(world, _spec(_sub("run_middle", middle, 1), name="Top"))  # a draft only
    found = _by_id(_usages(world, "child-key"))
    assert set(found) == {child, middle, top}
    assert found[child]["via"] == [] and found[child]["versions"] == [1]
    via = [{"workflow_id": child, "name": "Child", "version": 1}]
    assert found[middle]["via"] == via and found[middle]["versions"] == [] and found[middle]["draft"] is False
    assert found[top]["via"] == via


def test_an_agent_uses_a_secret_itself_or_through_a_workflow_tool(world: World):
    _secret(world, "own")
    _secret(world, "tool-key")
    child = _workflow(world, _spec(_http("post", headers={"A": "secret:tool-key"}), name="Tool"), publish=True)
    caller = _agent(world, workflow_tools=[{"workflow_id": child}])
    direct = _agent(world)
    _publish(world, direct, "agents")
    with world.app.state.database_engine.begin() as conn:  # a stored spec that carries a reference
        conn.execute(
            text("UPDATE agents SET draft_spec = jsonb_set(draft_spec, '{context_fields}', CAST(:v AS jsonb)) WHERE id = :a"),
            {"v": json.dumps([{"name": "k", "description": "secret:own"}]), "a": direct},
        )
    (use,) = _usages(world, "own")["usages"]
    assert (use["kind"], use["id"], use["draft"], use["versions"], use["latest_version"]) == ("agent", direct, True, [], 1)
    found = _by_id(_usages(world, "tool-key"))
    assert found[caller]["kind"] == "agent" and found[caller]["via"] == [{"workflow_id": child, "name": "Tool", "version": 1}]


def test_connections_webhook_triggers_oauth_clients_and_mcp_headers_are_uses(world: World):
    for name in ("kb-token", "hook-key", "client-key", "header-key"):
        _secret(world, name)
    c, h = world.client, world.h("ann")
    connection = c.post(f"{API}/settings/connections", headers=h, json={
        "name": "Repo", "kind": "api_token", "config": {"provider": "github"}, "credential_refs": {"token": "secret:kb-token"},
    })
    assert connection.status_code == 201, connection.text
    target = _workflow(world, _spec(), publish=True)
    trigger = c.post(f"{API}/webhook-triggers", headers=h, json={
        "name": "push", "workflow_id": target, "version": 1, "preset": "github", "secrets": ["secret:hook-key"],
        "actions": {"start": {"payload_schema": {"type": "object"}, "input_map": {}}},
    })
    assert trigger.status_code == 201, trigger.text
    client = c.put(f"{API}/oauth-clients/google", headers=h, json={"client_id": "cid", "client_secret_ref": "secret:client-key"})
    assert client.status_code == 200, client.text
    server = c.post(f"{API}/mcp-servers", headers=h, json={
        "name": "tickets", "url": "https://example.com/mcp", "headers": {"Authorization": "Bearer secret:header-key"},
    })
    assert server.status_code in (200, 201), server.text

    def one(name: str) -> tuple[str, str, str]:
        body = _usages(world, name)
        assert body["unused"] is False and body["incomplete"] is False
        (use,) = body["usages"]
        return use["kind"], use["id"], use["name"]

    assert one("kb-token") == ("connection", connection.json()["id"], "Repo")
    assert one("hook-key") == ("webhook_trigger", trigger.json()["id"], "push")
    assert one("client-key") == ("oauth_client", "google", "google")
    assert one("header-key") == ("mcp_server", server.json()["id"], "tickets")


def test_headers_that_cannot_be_read_never_make_a_secret_look_unused(world: World, monkeypatch):
    _secret(world, "header-key")
    r = world.client.post(f"{API}/mcp-servers", headers=world.h("ann"), json={
        "name": "tickets", "url": "https://example.com/mcp", "headers": {"Authorization": "secret:header-key"},
    })
    assert r.status_code in (200, 201), r.text
    monkeypatch.delenv(KEY_ENV)
    body = _usages(world, "header-key")
    assert body == {"name": "header-key", "unused": False, "incomplete": True, "usages": []}


def test_a_managed_servers_environment_reference_is_a_use(runtime_world):  # noqa: F811
    client, app, _fake, tenant_of = runtime_world
    tenant, h = tenant_of()
    try:
        assert client.put(f"{API}/secrets/slack-token", headers=h, json={"value": FAKE_VALUE}).status_code == 200
        entry = make_entry()
        app.state.seed(entry)
        r = client.post(f"{MCP_BASE}/from-catalog", headers=h,
                        json={"catalog_name": entry.name, "env": {"API_TOKEN": "secret:slack-token"}})
        assert r.status_code == 201, r.text
        body = client.get(f"{API}/secrets/slack-token/usages", headers=h).json()
        assert [(u["kind"], u["id"]) for u in body["usages"]] == [("mcp_server", r.json()["id"])]
        assert body["incomplete"] is False
    finally:
        with app.state.database_engine.begin() as conn:
            conn.execute(text("DELETE FROM tenant_secrets WHERE tenant_id = :t"), {"t": tenant})


def test_archived_definitions_are_listed_but_do_not_keep_a_secret_in_use(world: World):
    _secret(world, "old-key")
    wid = _workflow(world, _spec(_http("post", headers={"A": "secret:old-key"})))
    assert world.client.post(f"{API}/workflows/{wid}/archive", headers=world.h("ann")).status_code == 200
    body = _usages(world, "old-key")
    assert body["unused"] is True and [(u["id"], u["archived"]) for u in body["usages"]] == [(wid, True)]


def test_another_tenants_definitions_and_secrets_stay_unseen(world: World):
    other = f"t{uuid.uuid4().hex[:10]}"
    world.tenants.append(other)
    _secret(world, "shared-name")
    _secret(world, "shared-name", tenant=other)
    r = world.client.post(f"{API}/workflows", headers=_h(other), json={"spec": _spec(_http("post", headers={"A": "secret:shared-name"}))})
    assert r.status_code == 201, r.text
    theirs = r.json()["id"]
    assert _usages(world, "shared-name") == {"name": "shared-name", "unused": True, "incomplete": False, "usages": []}
    assert world.client.get(f"{API}/workflows/{theirs}/secrets-used", headers=world.h("ann")).status_code == 404
    _secret(world, "only-theirs", tenant=other)
    r = world.client.get(f"{API}/secrets/only-theirs/usages", headers=world.h("ann"))
    assert r.status_code == 404 and r.json()["code"] == "secret_not_found"
    # A step of ours that names their workflow reaches nothing of theirs.
    mine = _workflow(world, _spec(_sub("run", theirs)))
    assert world.client.get(f"{API}/workflows/{mine}/secrets-used", headers=world.h("ann")).json() == {"secrets": []}


def test_a_caller_sees_only_the_usages_it_may_read_and_the_unused_flag_stays_true_to_the_tenant(world: World):
    _secret(world, "token")
    shown = _workflow(world, _spec(_http("post", headers={"A": "secret:token"}), name="Shown"))
    hidden = _workflow(world, _spec(_http("post", headers={"A": "secret:token"}), name="Hidden"), publish=True)
    parent = _workflow(world, _spec(_sub("run", hidden), name="Parent"))
    assert world.client.put(f"{API}/oauth-clients/google", headers=world.h("ann"),
                            json={"client_id": "cid", "client_secret_ref": "secret:token"}).status_code == 200
    # Written to the store: the API lets neither of the two take the other's secret, but a row from before may.
    ConnectionStore(world.app.state.database_engine).create(
        world.tenant, name="Repo", kind="api_token", base_url=None, config={"provider": "github"},
        credential_refs={"token": "secret:token"}, service="github",
    )
    assert len(_usages(world, "token")["usages"]) == 5

    world.use(Hiding({("workflow", hidden)}, refused={"read", "manage_connections"}))
    body = _usages(world, "token")
    assert [u["id"] for u in body["usages"]] == [shown]  # not the hidden one, nor the parent that only uses it through it
    assert "Hidden" not in json.dumps(body) and hidden not in json.dumps(body) and parent not in json.dumps(body)
    assert body["unused"] is False
    # Only hidden uses left: still not unused.
    assert world.client.post(f"{API}/workflows/{shown}/archive", headers=world.h("ann")).status_code == 200
    assert _usages(world, "token")["unused"] is False

    world.use(Hiding({("secret", "token")}))
    assert world.client.get(f"{API}/secrets/token/usages", headers=world.h("ann")).status_code == 404


def test_the_list_carries_usages_on_request_and_filters_the_unused(world: World):
    _secret(world, "idle")
    _secret(world, "busy")
    world.client.put(f"{API}/secrets/idle/tags", json={"tags": ["old"]}, headers=world.h("ann"))
    wid = _workflow(world, _spec(_http("post", headers={"A": "secret:busy"})))
    h = world.h("ann")
    plain = world.client.get(f"{API}/secrets", headers=h).json()
    assert all("usages" not in s and "unused" not in s for s in plain)
    full = {s["name"]: s for s in world.client.get(f"{API}/secrets?usages=true", headers=h).json()}
    assert full["idle"]["unused"] is True and full["idle"]["usages"] == [] and full["idle"]["incomplete"] is False
    assert full["busy"]["unused"] is False and [u["id"] for u in full["busy"]["usages"]] == [wid]
    unused = world.client.get(f"{API}/secrets?unused=true", headers=h).json()
    assert [s["name"] for s in unused] == ["idle"] and unused[0]["unused"] is True
    assert [s["name"] for s in world.client.get(f"{API}/secrets?unused=true&tag=old", headers=h).json()] == ["idle"]
    assert world.client.get(f"{API}/secrets?unused=true&tag=other", headers=h).json() == []


def test_a_workflow_page_lists_the_secrets_it_uses(world: World):
    _secret(world, "child-key")
    _secret(world, "live-key")
    child = _workflow(world, _spec(_http("post", headers={"A": "secret:child-key"}), name="Child"), publish=True)
    wid = _workflow(world, _spec(_http("post", headers={"A": "secret:live-key"}), _sub("run", child)), publish=True)
    _draft(world, wid, _spec(_http("post", headers={"A": "secret:not-stored"}), name="Next"))
    body = world.client.get(f"{API}/workflows/{wid}/secrets-used", headers=world.h("ann")).json()
    assert body == {"secrets": [
        {"name": "child-key", "exists": True, "draft": False, "published": False, "latest_version": 1,
         "via": [{"workflow_id": child, "name": "Child", "version": 1}]},
        {"name": "live-key", "exists": True, "draft": False, "published": True, "latest_version": 1, "via": []},
        {"name": "not-stored", "exists": False, "draft": True, "published": False, "latest_version": 1, "via": []},
    ]}


def test_the_reverse_view_needs_read_and_hides_what_the_caller_may_not_see(world: World):
    _secret(world, "child-key")
    _secret(world, "token")
    child = _workflow(world, _spec(_http("post", headers={"A": "secret:child-key"}), name="Child"), publish=True)
    wid = _workflow(world, _spec(_http("post", headers={"A": "secret:token"}), _sub("run", child)))
    agent = _agent(world, workflow_tools=[{"workflow_id": child}])
    url = f"{API}/workflows/{wid}/secrets-used"
    h = world.h("ann")
    got = world.client.get(f"{API}/agents/{agent}/secrets-used", headers=h).json()["secrets"]
    assert [(s["name"], s["via"][0]["workflow_id"]) for s in got] == [("child-key", child)]

    world.use(Hiding({("workflow", child), ("secret", "token")}))
    seen = world.client.get(url, headers=h).json()["secrets"]
    # The spec itself names `token`, so the name shows; whether such a secret is stored does not.
    assert [(s["name"], s["exists"]) for s in seen] == [("token", None)]
    assert world.client.get(f"{API}/agents/{agent}/secrets-used", headers=h).json() == {"secrets": []}

    world.use(Hiding({("workflow", wid), ("agent", agent)}))
    assert world.client.get(url, headers=h).status_code == 404
    assert world.client.get(f"{API}/agents/{agent}/secrets-used", headers=h).status_code == 404
    assert world.client.get(f"{API}/workflows/{uuid.uuid4()}/secrets-used", headers=h).status_code == 404
