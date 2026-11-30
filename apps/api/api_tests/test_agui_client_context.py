"""The AG-UI standard `context` on agent runs: mapping onto `context_fields`, the opt-in free-form
client context, what is stored for recovery, and the agent info clients discover both from."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import pytest
from sqlalchemy import text

from eap_schemas.client_context import client_context_size

from .conftest import get_auth_header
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

pytestmark = requires_pg

FIELDS = [
    {"name": "page", "type": "string", "required": True, "max_length": 40, "description": "The open page"},
    {"name": "items", "type": "integer"},
    {"name": "plan", "type": "enum", "values": ["free", "pro"]},
    {"name": "note", "type": "string"},
]
SPEC: dict[str, Any] = {
    "spec_version": 1,
    "name": "Context agent",
    "instructions": "Help on {{context.page}}.",
    "model": {"provider": "test", "name": "echo"},
    "tools": [],
    "model_settings": {},
    "context_fields": FIELDS,
}
OPEN = {**SPEC, "accept_client_context": True}


def entry(description: str, value: Any) -> dict[str, Any]:
    return {"description": description, "value": value}


def publish(client, tenant: str, spec: dict[str, Any]) -> str:
    h = get_auth_header(tenant, "alice")
    r = client.post("/api/v1/agents", json={"spec": spec}, headers=h)
    assert r.status_code == 201, r.text
    agent_id = r.json()["id"]
    assert client.post(f"/api/v1/agents/{agent_id}/versions", headers=h).status_code == 201
    return agent_id


def run(client, tenant: str, agent_id: str, context: list[Any], *, thread: str = "t1", run_id: str = "r1",
        options: dict[str, Any] | None = None):
    payload = body(thread, run_id, user("u1", "hello"), context=context,
                   forwardedProps={} if options is None else {"pydanticos": options})
    return post(client, agent_id, payload, get_auth_header(tenant, "alice"))


def stored(app, tenant: str) -> list[tuple[Any, Any]]:
    with app.state.database_engine.connect() as conn:
        return [tuple(r) for r in conn.execute(
            text("SELECT request_context, client_context FROM runs WHERE tenant_id = :t ORDER BY created_at"),
            {"t": tenant},
        )]


# --------------------------------------------------------------------------- mapping


def test_context_entries_fill_the_declared_fields(ag, tenant):
    client, app = ag
    agent_id = publish(client, tenant, SPEC)
    status, error, _ = run(client, tenant, agent_id, [
        entry("page", '"checkout"'), entry("items", "3"), entry("plan", "pro"), entry("The cart", "3 things"),
    ])
    assert status == 200, error
    # The unmapped entry is ignored while the agent does not accept client context.
    assert stored(app, tenant) == [({"page": "checkout", "items": 3, "plan": "pro"}, None)]


def test_request_context_wins_over_a_context_entry(ag, tenant):
    client, app = ag
    agent_id = publish(client, tenant, SPEC)
    status, error, _ = run(
        client, tenant, agent_id, [entry("page", "from-context"), entry("items", "not a number"), entry("note", "n")],
        options={"requestContext": {"page": "from-options", "items": 2}},
    )
    assert status == 200, error
    assert stored(app, tenant)[0][0] == {"page": "from-options", "items": 2, "note": "n"}


@pytest.mark.parametrize(
    ("context", "options", "field", "code"),
    [
        ([entry("page", "p"), entry("items", "SENTINEL-1")], None, "items", "int_type"),
        ([entry("page", "p"), entry("plan", "SENTINEL-2")], None, "plan", "enum"),
        ([entry("page", "SENTINEL-3" * 5)], None, "page", "string_too_long"),
        ([], None, "page", "missing"),
        ([entry("page", "null")], None, "page", "missing"),
        ([entry("page", "p"), entry("note", "SENTINEL-4" * 900)], None, None, "too_large"),
        ([entry("page", "p")], {"requestContext": {"SENTINEL-5": 1}}, "SENTINEL-5", "extra_forbidden"),
        ([entry("page", "p"), entry("tenant_id", "SENTINEL-6")], None, "tenant_id", "reserved_name"),
        ([entry("page", "p"), entry("user_id", "SENTINEL-7")], None, "user_id", "reserved_name"),
        ([entry("page", "p"), entry("run_id", "SENTINEL-8")], None, "run_id", "reserved_name"),
    ],
)
def test_a_bad_value_is_422_like_request_context_and_nothing_is_recorded(ag, tenant, context, options, field, code):
    client, app = ag
    agent_id = publish(client, tenant, SPEC)
    status, error, _ = run(client, tenant, agent_id, context, options=options)
    assert status == 422, error
    item = error["detail"][0]
    assert item["type"] == code
    assert item["loc"] == ["body", "request_context", *([field] if field else [])]
    if options is None:
        assert "SENTINEL" not in str(error)
    assert runs_of(app, tenant) == []


def test_reserved_names_are_refused_for_an_agent_without_context_fields(ag, tenant):
    client, app = ag
    agent_id = publish(client, tenant, {k: v for k, v in SPEC.items() if k not in ("context_fields", "instructions")})
    status, error, _ = run(client, tenant, agent_id, [entry("user_id", "mallory")])
    assert status == 422 and error["detail"][0]["type"] == "reserved_name"
    assert "mallory" not in str(error) and runs_of(app, tenant) == []


def test_malformed_context_stays_ignored(ag, tenant):
    client, app = ag
    agent_id = publish(client, tenant, {**OPEN, "context_fields": [], "instructions": "hi"})
    status, error, _ = run(client, tenant, agent_id, ["text", 3, {"value": "no description"}])
    assert status == 200, error
    assert stored(app, tenant) == [(None, None)]


# --------------------------------------------------------------------------- the free-form block


def test_an_accepting_agent_stores_the_unmapped_entries(ag, tenant):
    client, app = ag
    agent_id = publish(client, tenant, OPEN)
    status, error, _ = run(client, tenant, agent_id, [
        entry("page", "checkout"), entry("The cart", "3 things"), entry("Filters", {"colour": "red"}),
    ])
    assert status == 200, error
    assert stored(app, tenant) == [(
        {"page": "checkout"},
        [{"description": "The cart", "value": "3 things"}, {"description": "Filters", "value": '{"colour":"red"}'}],
    )]


def test_a_field_entry_overridden_by_request_context_is_not_free_form(ag, tenant):
    client, app = ag
    agent_id = publish(client, tenant, OPEN)
    status, error, _ = run(client, tenant, agent_id, [entry("page", "x")], options={"requestContext": {"page": "y"}})
    assert status == 200, error
    assert stored(app, tenant) == [({"page": "y"}, None)]


def test_the_free_form_cap_is_422_and_configurable(ag, tenant, monkeypatch):
    client, app = ag
    agent_id = publish(client, tenant, OPEN)
    big = [entry("blob", "SENTINEL" * 1100)]
    status, error, _ = run(client, tenant, agent_id, [entry("page", "p"), *big])
    assert status == 422
    assert error["detail"][0]["type"] == "client_context_too_large" and error["detail"][0]["loc"] == ["body", "context"]
    assert "8192 bytes" in error["detail"][0]["msg"] and "SENTINEL" not in str(error)
    assert runs_of(app, tenant) == []

    exact = [{"description": "d", "value": "v" * 50}]
    monkeypatch.setenv("EAP_AGUI_CLIENT_CONTEXT_MAX_BYTES", str(client_context_size(exact) - 1))
    status, error, _ = run(client, tenant, agent_id, [entry("page", "p"), *exact])
    assert status == 422 and error["detail"][0]["type"] == "client_context_too_large"
    monkeypatch.setenv("EAP_AGUI_CLIENT_CONTEXT_MAX_BYTES", str(client_context_size(exact)))
    status, error, _ = run(client, tenant, agent_id, [entry("page", "p"), *exact])
    assert status == 200, error


def test_the_cap_does_not_apply_to_ignored_entries(ag, tenant):
    client, app = ag
    agent_id = publish(client, tenant, SPEC)
    status, error, _ = run(client, tenant, agent_id, [entry("page", "p"), entry("blob", "x" * 20_000)])
    assert status == 200, error
    assert stored(app, tenant)[0][1] is None


# --------------------------------------------------------------------------- durability


def test_a_replay_keeps_the_recorded_context_and_relaunches_it(ag, tenant, worker):
    client, app = ag
    agent_id = publish(client, tenant, OPEN)
    worker.hold = True
    first = [entry("page", "first"), entry("cart", "one")]
    with client.stream(
        "POST", f"/api/v1/ag-ui/agents/{agent_id}", headers=get_auth_header(tenant, "alice"),
        json=body("t1", "r1", user("u1", "hello"), context=first),
    ) as response:
        assert response.status_code == 200
        from .test_agui6_agent_endpoints import complete

        run_id = worker.calls[0][0]
        complete(app, tenant, run_id, "done")
        response.read()
    status, error, _ = run(client, tenant, agent_id, [entry("page", "second"), entry("cart", "two")])
    assert status == 200, error
    assert stored(app, tenant) == [({"page": "first"}, [{"description": "cart", "value": "one"}])]
    assert len(runs_of(app, tenant)) == 1


def test_each_turn_stores_its_own_context(ag, tenant):
    client, app = ag
    agent_id = publish(client, tenant, OPEN)
    h = get_auth_header(tenant, "alice")
    for n, cart in ((1, "one"), (2, "two")):
        status, error, _ = post(client, agent_id, body(
            "t1", f"r{n}", user(f"u{n}", "hello"), context=[entry("page", f"p{n}"), entry("cart", cart)]), h)
        assert status == 200, error
    assert [s[1][0]["value"] for s in stored(app, tenant)] == ["one", "two"]


def test_the_thread_history_never_holds_the_client_context(ag, tenant):
    client, app = ag
    agent_id = publish(client, tenant, OPEN)
    run(client, tenant, agent_id, [entry("page", "p"), entry("cart", "SENTINEL-CART")])
    r = client.get(f"/api/v1/ag-ui/agents/{agent_id}/threads/t1", headers=get_auth_header(tenant, "alice"))
    assert r.status_code == 200 and "SENTINEL-CART" not in r.text


# --------------------------------------------------------------------------- no values in logs


def test_values_and_descriptions_never_reach_the_logs(ag, tenant, caplog):
    client, _ = ag
    agent_id = publish(client, tenant, OPEN)
    caplog.set_level(logging.WARNING, logger="httpx")  # the test client's own request lines
    caplog.set_level(logging.DEBUG)  # last: it also sets the capture handler's level
    status, error, _ = run(client, tenant, agent_id, [
        entry("page", "SENTINEL-PAGE"), entry("SENTINEL-DESC", "SENTINEL-FREE"),
    ])
    assert status == 200, error
    run(client, tenant, agent_id, [entry("page", "p"), entry("items", "SENTINEL-BAD")], run_id="r2")
    run(client, tenant, agent_id, [entry("page", "p"), entry("big", "SENTINEL-BIG" * 900)], run_id="r3")
    ours = [r for r in caplog.records if not r.name.startswith("sqlalchemy")]
    assert any(r.name == "eap_api.ag_ui.input" for r in ours)  # the capture works
    for record in ours:
        assert "SENTINEL" not in str(record.__dict__), record.name


# --------------------------------------------------------------------------- discovery


def _info(client, agent_id: str, headers: dict[str, str], query: str = ""):
    return client.get(f"/api/v1/ag-ui/agents/{agent_id}{query}", headers=headers)


def test_agent_info_lists_the_context_fields_and_the_flag(ag, tenant):
    client, _ = ag
    agent_id = publish(client, tenant, OPEN)
    r = _info(client, agent_id, get_auth_header(tenant, "alice"))
    assert r.status_code == 200, r.text
    assert r.json() == {
        "agentId": agent_id,
        "name": "Context agent",
        "version": 1,
        "acceptClientContext": True,
        "clientContextMaxBytes": 8192,
        "contextFields": [
            {"name": "page", "type": "string", "required": True, "description": "The open page", "maxLength": 40,
             "values": []},
            {"name": "items", "type": "integer", "required": False, "description": "", "maxLength": None, "values": []},
            {"name": "plan", "type": "enum", "required": False, "description": "", "maxLength": None,
             "values": ["free", "pro"]},
            {"name": "note", "type": "string", "required": False, "description": "", "maxLength": None, "values": []},
        ],
    }


def test_agent_info_of_a_plain_agent_and_of_an_older_version(ag, tenant):
    client, _ = ag
    h = get_auth_header(tenant, "alice")
    agent_id = publish(client, tenant, SPEC)
    plain = {**SPEC, "context_fields": [], "instructions": "hi"}
    current = client.get(f"/api/v1/agents/{agent_id}", headers=h)
    assert client.patch(
        f"/api/v1/agents/{agent_id}", json={"spec": plain}, headers={**h, "If-Match": current.headers["etag"]}
    ).status_code == 200
    assert client.post(f"/api/v1/agents/{agent_id}/versions", headers=h).status_code == 201
    latest = _info(client, agent_id, h).json()
    assert (latest["version"], latest["contextFields"], latest["acceptClientContext"]) == (2, [], False)
    assert latest["clientContextMaxBytes"] is None
    assert len(_info(client, agent_id, h, "?version=1").json()["contextFields"]) == 4
    assert _info(client, agent_id, h, "?version=9").status_code == 404
    assert _info(client, agent_id, h, "?version=0").status_code == 422


def test_agent_info_follows_the_run_routes_access_rules(ag, tenant):
    client, app = ag
    h = get_auth_header(tenant, "alice")
    agent_id = publish(client, tenant, SPEC)
    other = publish(client, tenant, SPEC)
    key = client.post("/api/v1/api-keys", json={"name": "k", "agent_ids": [agent_id]}, headers=h)
    assert key.status_code == 201, key.text
    kh = {"Authorization": f"Bearer {key.json()['key']}"}
    assert _info(client, agent_id, kh).status_code == 200
    assert _info(client, other, kh).json() == {"detail": "Agent not found"}
    stranger = f"t{uuid.uuid4().hex[:10]}"
    app.state.test_tenants.append(stranger)
    assert _info(client, agent_id, get_auth_header(stranger, "eve")).status_code == 404
    assert _info(client, str(uuid.uuid4()), h).status_code == 404
    assert _info(client, "nope", h).status_code == 404
    assert client.get(f"/api/v1/ag-ui/agents/{agent_id}").status_code == 401
    unpublished = client.post("/api/v1/agents", json={"spec": SPEC}, headers=h).json()["id"]
    assert _info(client, unpublished, h).status_code == 409
