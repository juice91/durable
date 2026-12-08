"""The control tools behind the Architect's MCP configuration (`mcp.server.connect`, `mcp.server.set_enabled`):
only a live Architect run may call them (the worker does, after a person approved), a connect takes an https URL and
secret references only, and the outbound policy and the tenant apply as for every registration."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from eap_run_store.secrets import SecretStore
from eap_secrets import load_keyring

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_architect_control_seam import cleanup_agents, seed_architect, token  # noqa: F401 - fixtures

pytestmark = requires_pg

URL = "https://mcp.example.com/mcp"


@pytest.fixture
def architect(world, secrets_key, cleanup_agents):  # noqa: F811
    """`(tenant, bearer)` of a live Architect run, with one stored secret `tok`."""
    tenant, _ = world.tenant_of()
    bearer = token(secrets_key, tenant, seed_architect(world, tenant))
    SecretStore(world.app.state.database_engine, load_keyring()).put(tenant, "tok", "tok-VALUE-123", created_by="studio")
    return tenant, bearer


def servers(world, tenant: str) -> list:  # noqa: F811
    return world.sql("SELECT id, name, url, enabled, runtime FROM mcp_servers WHERE tenant_id = :t", t=tenant)


def test_the_architect_connects_a_remote_server_with_a_secret_reference(world, architect):  # noqa: F811
    tenant, bearer = architect
    made = world.call(bearer, "mcp.server.connect",
                      {"name": "docs", "url": URL, "headers": {"Authorization": "Bearer secret:tok"}})
    assert not made.is_error, made.data
    assert (made.data["name"], made.data["url"], made.data["runtime"], made.data["enabled"]) == ("docs", URL, "external", True)
    assert made.data["header_names"] == ["authorization"] and "tok-VALUE" not in str(made.data)
    (row,) = servers(world, tenant)
    assert row.url == URL
    assert world.runtime.calls == []  # remote only: nothing is ever run


def test_a_connect_without_headers_is_fine(world, architect):  # noqa: F811
    tenant, bearer = architect
    assert not world.call(bearer, "mcp.server.connect", {"name": "open", "url": URL}).is_error
    assert len(servers(world, tenant)) == 1


@pytest.mark.parametrize("url", [
    "http://mcp.example.com/mcp",
    "ftp://mcp.example.com/mcp",
    "mcp.example.com/mcp",
    "https://user:pass-VALUE@mcp.example.com/mcp",
    "https://mcp.example.com/mcp?api_key=pass-VALUE",
    "https://mcp.example.com/mcp#pass-VALUE",
])
def test_a_connect_takes_a_plain_https_url_only(world, architect, url):  # noqa: F811
    tenant, bearer = architect
    reply = world.call(bearer, "mcp.server.connect", {"name": "docs", "url": url})
    assert reply.error["code"] == "url_refused", reply.data
    assert "pass-VALUE" not in str(reply.data) and servers(world, tenant) == []


def test_a_url_read_masked_is_not_registered(world, architect):  # noqa: F811
    tenant, bearer = architect
    reply = world.call(bearer, "mcp.server.connect", {"name": "docs", "url": "https://mcp.example.com/[REDACTED]/mcp"})
    assert reply.error["code"] == "mask_in_input" and reply.error["message"].startswith("url contains "), reply.data
    assert servers(world, tenant) == []


@pytest.mark.parametrize("value", [
    "tok-VALUE-123", "Bearer tok-VALUE-123", "Bearer secret:tok tok-VALUE-123", "tok-VALUE-123 secret:tok",
    "secret:Not A Name",
])
def test_a_header_value_must_be_a_secret_reference(world, architect, value):  # noqa: F811
    tenant, bearer = architect
    reply = world.call(bearer, "mcp.server.connect", {"name": "docs", "url": URL, "headers": {"Authorization": value}})
    assert reply.error["code"] == "secret_value_refused", reply.data
    assert "tok-VALUE" not in str(reply.data) and servers(world, tenant) == []


def test_a_header_reference_must_name_a_stored_secret_of_the_tenant(world, architect):  # noqa: F811
    tenant, bearer = architect
    other, _ = world.tenant_of("bob")
    SecretStore(world.app.state.database_engine, load_keyring()).put(other, "theirs", "x-VALUE", created_by="studio")
    for name in ("missing", "theirs"):
        reply = world.call(bearer, "mcp.server.connect", {"name": "docs", "url": URL, "headers": {"X-Key": f"secret:{name}"}})
        assert reply.error["code"] == "secret_not_found" and name in reply.error["message"], reply.data
    assert servers(world, tenant) == []


def test_the_outbound_policy_refuses_a_private_address(world, architect):  # noqa: F811
    tenant, bearer = architect
    reply = world.call(bearer, "mcp.server.connect", {"name": "meta", "url": "https://127.0.0.1/mcp"})
    assert reply.is_error and "refused by the outbound policy" in reply.error["message"], reply.data
    assert servers(world, tenant) == []


def test_enabling_and_disabling_a_server_stays_in_the_tenant(world, architect, secrets_key):  # noqa: F811
    tenant, bearer = architect
    server_id = world.call(bearer, "mcp.server.connect", {"name": "docs", "url": URL}).data["id"]
    off = world.call(bearer, "mcp.server.set_enabled", {"server_id": server_id, "enabled": False})
    assert not off.is_error and off.data["enabled"] is False, off.data
    on = world.call(bearer, "mcp.server.set_enabled", {"server_id": server_id, "enabled": True})
    assert on.data["enabled"] is True
    other, _ = world.tenant_of("bob")
    theirs = token(secrets_key, other, seed_architect(world, other))
    refused = world.call(theirs, "mcp.server.set_enabled", {"server_id": server_id, "enabled": False})
    assert refused.error["code"] == "not_found", refused.data
    assert [r.enabled for r in servers(world, tenant)] == [True]
    unknown = world.call(bearer, "mcp.server.set_enabled", {"server_id": str(uuid.uuid4()), "enabled": False})
    assert unknown.error["code"] == "not_found"


@pytest.mark.parametrize("tool,args", [
    ("mcp.server.connect", {"name": "docs", "url": URL}),
    ("mcp.server.set_enabled", {"server_id": str(uuid.uuid4()), "enabled": False}),
])
def test_only_the_architects_run_may_call_them(world, tool, args):  # noqa: F811
    tenant, headers = world.tenant_of()
    key = world.make_key(headers, scopes=["agui:run", "manage"])
    reply = world.call(key, tool, args)
    assert reply.error["code"] == "architect_only", reply.data
    assert servers(world, tenant) == []


def test_the_architects_model_is_never_offered_them(world, architect):  # noqa: F811
    _, bearer = architect

    async def tags():
        async with world.session(bearer) as client:
            return {t.name: set((t.meta or {}).get("fastmcp", {}).get("tags", ())) for t in await client.list_tools()}

    listed = asyncio.run(tags())
    for name in ("mcp.server.connect", "mcp.server.set_enabled"):
        assert {"manage", "internal"} <= listed[name]
