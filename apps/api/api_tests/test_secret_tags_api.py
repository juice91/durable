"""Tags on secrets: set with the value or later, listed and filtered by, audited; never touching the value."""

from __future__ import annotations

import logging
import uuid

import pytest
from sqlalchemy import text

from eap_run_store.secrets import SecretStore
from eap_secrets import KEY_ENV, generate_key, load_keyring

from .conftest import get_auth_header

FAKE_VALUE = "fake-not-a-real-credential-0001"
API = "/api/v1"


@pytest.fixture(autouse=True)
def _keyed(monkeypatch):
    monkeypatch.setenv(KEY_ENV, generate_key())


@pytest.fixture
def tenants(client):
    made: list[str] = []
    yield made
    with client.app.state.database_engine.begin() as conn:
        for t in made:
            conn.execute(text("DELETE FROM tenant_secrets WHERE tenant_id = :t"), {"t": t})


def _tenant(tenants, user: str = "alice") -> tuple[str, dict[str, str]]:
    t = f"t{uuid.uuid4().hex[:10]}"
    tenants.append(t)
    return t, get_auth_header(t, user)


def _put(client, h, name: str, **body):
    r = client.put(f"{API}/secrets/{name}", json={"value": FAKE_VALUE, **body}, headers=h)
    assert r.status_code == 200, r.text
    return r


def _listed(client, h, query: str = "") -> dict[str, list[str]]:
    r = client.get(f"{API}/secrets{query}", headers=h)
    assert r.status_code == 200, r.text
    return {s["name"]: s["tags"] for s in r.json()}


def _audit(client, tenant: str) -> list[dict]:
    with client.app.state.database_engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT actor_subject, resource_kind, resource_id, detail FROM audit_log "
            "WHERE tenant_id = :t AND action = 'secret.tags_change' ORDER BY at, id"
        ), {"t": tenant}).mappings().all()
    return [dict(r) for r in rows]


def test_tags_are_set_with_the_value_and_listed_sorted(client, tenants):
    _, h = _tenant(tenants)
    _put(client, h, "crm", tags=["team:sales", "env:prod", "env:prod"])
    _put(client, h, "plain")
    assert _listed(client, h) == {"crm": ["env:prod", "team:sales"], "plain": []}


def test_replacing_the_value_keeps_the_tags_unless_new_ones_are_sent(client, tenants):
    _, h = _tenant(tenants)
    _put(client, h, "crm", tags=["env:prod"])
    _put(client, h, "crm")
    assert _listed(client, h) == {"crm": ["env:prod"]}
    _put(client, h, "crm", tags=[])
    assert _listed(client, h) == {"crm": []}


def test_tags_are_edited_later_without_the_value(client, tenants):
    tenant, h = _tenant(tenants)
    _put(client, h, "crm", tags=["env:dev"])
    engine = client.app.state.database_engine
    before = client.get(f"{API}/secrets", headers=h).json()[0]
    r = client.put(f"{API}/secrets/crm/tags", json={"tags": ["env:prod", "rotate"]}, headers=h)
    assert r.status_code == 200 and r.json() == {"name": "crm", "tags": ["env:prod", "rotate"]}
    after = client.get(f"{API}/secrets", headers=h).json()[0]
    assert after["tags"] == ["env:prod", "rotate"]
    # `updated_at` keeps saying when the value last changed.
    assert after["updated_at"] == before["updated_at"]
    assert SecretStore(engine, load_keyring()).resolve(tenant, "crm") == FAKE_VALUE


def test_editing_tags_needs_no_platform_key(client, tenants, monkeypatch):
    _, h = _tenant(tenants)
    _put(client, h, "crm")
    monkeypatch.delenv(KEY_ENV)
    assert client.put(f"{API}/secrets/crm/tags", json={"tags": ["a"]}, headers=h).status_code == 200


def test_editing_an_unknown_or_another_tenants_secret_is_404(client, tenants):
    _, h = _tenant(tenants)
    _, other = _tenant(tenants)
    _put(client, h, "crm", tags=["mine"])
    for headers, name in ((h, "nope"), (other, "crm")):
        r = client.put(f"{API}/secrets/{name}/tags", json={"tags": ["x"]}, headers=headers)
        assert r.status_code == 404 and r.json()["code"] == "secret_not_found"
    assert _listed(client, h) == {"crm": ["mine"]} and _listed(client, other) == {}


@pytest.mark.parametrize(
    "tags", [["Upper"], ["has space"], ["a:b:c"], ["x" * 65], "env:prod", [1], [f"t{i}" for i in range(17)]],
)
def test_an_invalid_tag_list_is_refused_and_changes_nothing(client, tenants, tags):
    _, h = _tenant(tenants)
    _put(client, h, "crm", tags=["keep"])
    for url, body in ((f"{API}/secrets/crm/tags", {"tags": tags}), (f"{API}/secrets/crm", {"value": FAKE_VALUE, "tags": tags})):
        r = client.put(url, json=body, headers=h)
        assert r.status_code == 422 and r.json()["code"] == "secret_tag_invalid", r.text
        assert FAKE_VALUE not in r.text
    assert _listed(client, h) == {"crm": ["keep"]}


@pytest.mark.parametrize("body", [{}, {"tags": ["a"], "value": FAKE_VALUE}, [], "x"])
def test_the_tag_body_takes_tags_and_nothing_else(client, tenants, body):
    _, h = _tenant(tenants)
    _put(client, h, "crm")
    r = client.put(f"{API}/secrets/crm/tags", json=body, headers=h)
    assert r.status_code == 422 and FAKE_VALUE not in r.text


def test_the_list_filters_by_tag_and_several_tags_must_all_be_there(client, tenants):
    _, h = _tenant(tenants)
    _, other = _tenant(tenants)
    _put(client, h, "a", tags=["env:prod", "team:sales"])
    _put(client, h, "b", tags=["env:prod"])
    _put(client, h, "c", tags=["env:dev"])
    _put(client, other, "d", tags=["env:prod"])
    assert list(_listed(client, h, "?tag=env:prod")) == ["a", "b"]
    assert list(_listed(client, h, "?tag=env:prod&tag=team:sales")) == ["a"]
    assert _listed(client, h, "?tag=absent") == {}
    r = client.get(f"{API}/secrets?tag=Not%20A%20Tag", headers=h)
    assert r.status_code == 422 and r.json()["code"] == "secret_tag_invalid"


def test_every_tag_change_is_audited_with_names_and_tags_only(client, tenants, caplog):
    caplog.set_level(logging.DEBUG)
    tenant, h = _tenant(tenants)
    _put(client, h, "crm", tags=["env:dev", "keep"])
    client.put(f"{API}/secrets/crm/tags", json={"tags": ["env:prod", "keep"]}, headers=h)
    client.put(f"{API}/secrets/crm/tags", json={"tags": ["keep", "env:prod"]}, headers=h)  # the same set: no change
    _put(client, h, "crm")  # a new value only: no tag change
    _put(client, h, "crm", tags=[])
    _put(client, h, "untagged")
    rows = _audit(client, tenant)
    assert [(r["actor_subject"], r["resource_kind"], r["resource_id"], r["detail"]) for r in rows] == [
        ("alice", "secret", "crm", {"name": "crm", "added": "env:dev keep"}),
        ("alice", "secret", "crm", {"name": "crm", "added": "env:prod", "removed": "env:dev"}),
        ("alice", "secret", "crm", {"name": "crm", "removed": "env:prod keep"}),
    ]
    assert FAKE_VALUE not in str(rows) and FAKE_VALUE not in caplog.text


def test_the_audit_row_holds_a_full_set_of_long_tags(client, tenants):
    tenant, h = _tenant(tenants)
    tags = [f"{i:02d}" + "x" * 62 for i in range(16)]
    _put(client, h, "crm", tags=tags)
    assert _audit(client, tenant)[0]["detail"]["added"] == " ".join(tags)
