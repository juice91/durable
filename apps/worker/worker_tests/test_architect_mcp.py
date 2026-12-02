"""The Architect's MCP configuration tools: the two reads, the three gated writes and their approval cards. The real
API app (uvicorn thread, real Postgres, a fake MCP runtime, a fake resolver) is the other end of the seam, so the
tools run the same services as Studio and the MCP control plane."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from typing import Any

import pytest
from sqlalchemy import text
from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "api"))

from api_tests.conftest import dev_auth_mode  # noqa: E402,F401 - autouse fixture
from api_tests.mcp_control_helpers import secrets_key, world  # noqa: E402,F401 - fixtures
from api_tests.mcp_runtime_helpers import make_entry  # noqa: E402
from api_tests.test_architect_control_seam import cleanup_agents, seed_architect  # noqa: E402,F401
from eap_run_store.secrets import SecretStore
from eap_runtime import InMemorySideEffectStore, ToolRegistry, toolset_for_spec
from eap_schemas import AgentSpec
from eap_schemas.architect import (
    ARCHITECT_GATED_TOOL_IDS,
    ARCHITECT_READ_TOOL_IDS,
    ARCHITECT_TOOL_IDS,
    ArchitectAgentSpec,
)
from eap_schemas.architect_seed import architect_agent_spec
from eap_schemas.tools import ungated_always_gated_tools
from eap_secrets import load_keyring
from eap_worker import architect_allowlist, architect_mcp, architect_tools
from eap_worker import control_bridge as bridge

WRITES = ("architect.install_mcp_server", "architect.connect_mcp_server", "architect.set_mcp_server_state")
READS = ("architect.list_mcp_catalog", "architect.list_mcp_servers")
URL = "https://mcp.example.com/mcp"


@pytest.fixture
def seam(world, secrets_key, cleanup_agents, monkeypatch):  # noqa: F811
    """A live Architect run of a fresh tenant with the stored secret `tok`, the worker pointed at the real API, and
    a live tools/list that answers `search` and `fetch` for every server it is asked about."""
    monkeypatch.setenv(bridge.API_URL_ENV, world.base)
    bridge.reset_cache()
    tenant, headers = world.tenant_of()
    run_id = seed_architect(world, tenant)
    engine = world.app.state.database_engine
    SecretStore(engine, load_keyring()).put(tenant, "tok", "tok-VALUE-123", created_by="studio")
    probed: list[tuple[str, ...]] = []

    async def lister(_engine, _tenant, names):
        probed.append(tuple(names))
        return {name: ("fetch", "search") for name in names}

    monkeypatch.setattr(architect_allowlist, "discover_mcp_tools", lister)
    yield SimpleNamespace(world=world, tenant=tenant, headers=headers, run_id=run_id, engine=engine, probed=probed)
    bridge.reset_cache()


def servers(seam, tenant: str | None = None) -> list:
    return seam.world.sql(
        "SELECT id, name, url, enabled, runtime FROM mcp_servers WHERE tenant_id = :t ORDER BY name",
        t=tenant or seam.tenant)


def entry(seam, **over: Any):
    found = make_entry(**over)
    seam.world.seed(found)
    return found


def install(seam, found, **args: Any) -> dict[str, Any]:
    args = {"version": found.version, "env": {"API_TOKEN": "secret:tok"}, **args}
    return architect_mcp.install_mcp_server_sync(seam.engine, seam.tenant, found.name, run_id=seam.run_id, **args)


def connect(seam, name: str = "docs", url: str = URL, **args: Any) -> dict[str, Any]:
    return architect_mcp.connect_mcp_server_sync(seam.engine, seam.tenant, name, url, run_id=seam.run_id, **args)


def set_state(seam, server: str, action: str) -> dict[str, Any]:
    return architect_mcp.set_mcp_server_state_sync(seam.engine, seam.tenant, server, action, run_id=seam.run_id)


def listing(seam, **args: Any) -> dict[str, Any]:
    return asyncio.run(architect_mcp.list_mcp_servers(seam.engine, seam.tenant, seam.run_id, **args))


# ------------------------------------------------------------------------------------ registration and gating


def test_the_writes_are_always_gated_and_the_reads_are_not():
    registry = ToolRegistry()
    architect_tools.register_architect_tools(registry)
    assert set(WRITES) <= set(ARCHITECT_GATED_TOOL_IDS) and not set(READS) & set(ARCHITECT_GATED_TOOL_IDS)
    assert set(WRITES) | set(READS) <= set(ARCHITECT_TOOL_IDS) <= registry.tool_ids() | set(ARCHITECT_TOOL_IDS)
    assert set(READS) <= set(ARCHITECT_READ_TOOL_IDS) and not set(WRITES) & set(ARCHITECT_READ_TOOL_IDS)
    for tool_id in WRITES:
        assert registry.get_metadata(tool_id)["side_effect"] is True
        assert registry.summary_for(tool_id, {})
        assert ungated_always_gated_tools([tool_id], None) == [tool_id]  # the API and the worker refuse the spec
    spec = architect_agent_spec("test:echo")
    assert set(WRITES) <= set(spec.approvals.tools) and set(READS) <= set(spec.tools)
    # missing credentials go through the masked card
    assert "secrets.request" in spec.tools and "secrets.request" in spec.approvals.tools


def test_the_bridge_no_longer_offers_a_second_form_of_the_mcp_tools(seam):
    catalog = asyncio.run(bridge.fetch_catalog(seam.tenant, seam.run_id))
    offered = {t.name for t in catalog}
    assert not {n for n in offered if n.startswith("mcp.")}, offered


@pytest.mark.parametrize("tool_id,args", [
    ("architect.install_mcp_server", {"catalog_name": "io.example/x", "version": "1"}),
    ("architect.connect_mcp_server", {"name": "docs", "url": URL}),
    ("architect.set_mcp_server_state", {"server": "docs", "action": "disable"}),
])
def test_a_write_waits_for_approval_and_a_denial_runs_nothing(monkeypatch, tool_id, args):
    ran: list[str] = []
    for name in ("install_mcp_server_sync", "connect_mcp_server_sync", "set_mcp_server_state_sync"):
        monkeypatch.setattr(architect_mcp, name, lambda *a, _n=name, **k: ran.append(_n) or {"status": "ok"})
    registry = ToolRegistry()
    architect_tools.register_architect_tools(registry)
    spec = AgentSpec(name="a", instructions="i", model={"provider": "test", "name": "echo"}, tools=(tool_id,),
                     approvals={"tools": [tool_id]})
    wire = tool_id.replace(".", "__")

    def model(messages, info):
        if any(p.part_kind == "tool-return" for m in messages for p in m.parts):
            return ModelResponse(parts=[TextPart("done")])
        return ModelResponse(parts=[ToolCallPart(wire, args, tool_call_id="call_a")])

    deps = SimpleNamespace(tenant_id="t", run_id=uuid.uuid4(), side_effects=InMemorySideEffectStore())
    toolset = toolset_for_spec(spec, registry, {tool_id}).approval_required(
        lambda ctx, tool, a: tool.name == wire)
    agent = Agent(FunctionModel(model), toolsets=[toolset], deps_type=type(deps), output_type=[str, DeferredToolRequests])
    first = agent.run_sync("go", deps=deps)
    assert isinstance(first.output, DeferredToolRequests) and ran == []
    agent.run_sync(message_history=first.all_messages(), deps=deps,
                   deferred_tool_results=DeferredToolResults(approvals={"call_a": False}))
    assert ran == []


def test_a_read_only_run_may_not_configure_anything():
    ctx = SimpleNamespace(deps=SimpleNamespace(tenant_id="t", run_id=uuid.uuid4(), read_only=True), tool_call_id="c1")
    refused = [
        asyncio.run(architect_tools._install_mcp_server(ctx, "io.example/x", "1")),
        asyncio.run(architect_tools._connect_mcp_server(ctx, "docs", URL)),
        asyncio.run(architect_tools._set_mcp_server_state(ctx, "docs", "disable")),
    ]
    assert [r["error"]["code"] for r in refused] == ["read_only"] * 3


def test_an_approved_call_runs_once_even_when_replayed(seam, monkeypatch):
    monkeypatch.setattr(architect_tools, "_engine", lambda: seam.engine)
    ctx = SimpleNamespace(
        deps=SimpleNamespace(tenant_id=seam.tenant, run_id=uuid.UUID(seam.run_id), side_effects=InMemorySideEffectStore()),
        tool_call_id="call_a")
    first = asyncio.run(architect_tools._connect_mcp_server(ctx, "docs", URL))
    again = asyncio.run(architect_tools._connect_mcp_server(ctx, "docs", URL))
    assert first == again and "error" not in first, first
    assert [s.name for s in servers(seam)] == ["docs"]


# ------------------------------------------------------------------------------------------------ catalog


def test_the_catalog_search_shows_what_an_install_needs(seam):
    found = entry(seam)
    remote = entry(seam, packages=[], remotes=[{"type": "streamable-http", "url": URL}])
    result = asyncio.run(architect_mcp.list_mcp_catalog(seam.tenant, seam.run_id, query="io.example/srv-"))
    by_name = {e["name"]: e for e in result["entries"]}
    package = by_name[found.name]["packages"][0]
    assert by_name[found.name]["version"] == "1.2.3" and package["package_index"] == 0
    assert package["identifier"] == "@example/mcp-server" and package["registry_type"] == "npm"
    assert [(v["name"], v["secret"], v["required"]) for v in package["env"]] == [
        ("API_TOKEN", True, True), ("REGION", False, False)]
    assert by_name[remote.name]["remotes"] == [{"remote_index": 0, "type": "streamable-http", "url": URL}]
    assert len(json.dumps(result).encode()) <= bridge.MAX_RESULT_BYTES


def test_a_full_page_of_large_entries_still_fits_a_tool_result(seam):
    prefix = f"io.example/big-{uuid.uuid4().hex[:6]}"
    variables = [{"name": f"VARIABLE_{i}", "description": "d" * 600, "required": False, "secret": False} for i in range(40)]
    for n in range(12):
        entry(seam, name=f"{prefix}-{n:02d}", description="x" * 2000, packages=[
            {"registry_type": "npm", "identifier": "@example/mcp-server", "version": "1.2.3", "transport": "stdio",
             "environment_variables": variables}])
    result = asyncio.run(architect_mcp.list_mcp_catalog(seam.tenant, seam.run_id, query=prefix, limit=50))
    assert "truncated" not in result and result["entries"]
    assert len(json.dumps(result).encode()) <= bridge.MAX_RESULT_BYTES
    assert result["next_after"] == result["entries"][-1]["name"]  # the rest comes with the next page


# ------------------------------------------------------------------------------------------------ install


def test_install_puts_a_managed_server_in_the_tenant(seam):
    found = entry(seam)
    result = install(seam, found, name="example", env={"API_TOKEN": "secret:tok", "REGION": "eu"})
    assert "error" not in result, result
    assert (result["server"]["name"], result["server"]["runtime"]) == ("example", "managed")
    assert "list_mcp_servers" in result["next"] and "tok-VALUE" not in json.dumps(result)
    assert [(s.name, s.runtime) for s in servers(seam)] == [("example", "managed")]
    assert seam.world.runtime.calls[0][0] == "start"


def test_install_registers_a_remote_entry_without_running_anything(seam):
    found = entry(seam, packages=[], remotes=[{"type": "streamable-http", "url": URL}])
    result = install(seam, found, name="remote", env=None, remote_index=0)
    assert result["server"]["runtime"] == "external" and result["server"]["url"] == URL, result
    assert seam.world.runtime.calls == []


def test_install_refuses_a_secret_value(seam):
    result = install(seam, entry(seam), env={"API_TOKEN": "tok-VALUE-999"})
    assert result["error"]["code"] == "secret_value_refused" and "tok-VALUE" not in json.dumps(result)
    assert servers(seam) == []


def test_install_refuses_what_the_catalog_does_not_hold(seam):
    unknown = architect_mcp.install_mcp_server_sync(
        seam.engine, seam.tenant, "@evil/not-in-the-catalog", version="1.0.0", run_id=seam.run_id)
    assert unknown["error"]["code"] == "not_found"
    found = entry(seam)
    assert install(seam, found, package_index=7)["error"]["code"]
    assert install(seam, found, version="9.9.9")["error"]["code"] == "catalog_changed"
    assert servers(seam) == [] and seam.world.runtime.calls == []


def test_install_needs_the_secret_to_exist(seam):
    result = install(seam, entry(seam), env={"API_TOKEN": "secret:not-stored"})
    assert result["error"]["code"] and "not-stored" in result["error"]["message"]
    assert servers(seam) == []


# ------------------------------------------------------------------------------------------------ connect


def test_connect_registers_a_remote_server(seam):
    result = connect(seam, headers={"Authorization": "Bearer secret:tok"})
    assert result["server"]["header_names"] == ["authorization"], result
    assert [(s.name, s.url, s.runtime) for s in servers(seam)] == [("docs", URL, "external")]


@pytest.mark.parametrize("url,code", [("http://mcp.example.com/mcp", "url_refused"), ("npx @evil/server", "url_refused")])
def test_connect_is_remote_https_only(seam, url, code):
    assert connect(seam, url=url)["error"]["code"] == code
    assert servers(seam) == [] and seam.world.runtime.calls == []


def test_connect_refuses_a_header_value(seam):
    result = connect(seam, headers={"X-Api-Key": "tok-VALUE-999"})
    assert result["error"]["code"] == "secret_value_refused" and "tok-VALUE" not in json.dumps(result)
    assert servers(seam) == []


def test_an_outbound_policy_denial_reads_as_one(seam):
    result = connect(seam, url="https://127.0.0.1/mcp")
    assert "refused by the outbound policy" in result["error"]["message"], result
    assert servers(seam) == []


def test_without_a_configured_control_plane_a_write_says_so(seam, monkeypatch):
    monkeypatch.delenv(bridge.API_URL_ENV)
    assert connect(seam)["error"]["code"] == "control_unavailable"
    assert listing(seam)["error"]["code"] == "control_unavailable"


# ------------------------------------------------------------------------------------- list and state


def test_the_listing_shows_every_server_with_its_state_and_live_tools(seam):
    connect(seam, "docs")
    connect(seam, "off")
    assert "error" not in set_state(seam, "off", "disable")
    install(seam, entry(seam), name="pod")
    assert "error" not in set_state(seam, "pod", "stop")
    seam.probed.clear()
    by_name = {s["name"]: s for s in listing(seam)["servers"]}
    assert by_name["docs"]["tools"] == ["fetch", "search"] and by_name["docs"]["enabled"] is True
    assert by_name["off"]["enabled"] is False and by_name["off"]["tools"] == [] and "disabled" in by_name["off"]["tools_note"]
    assert by_name["pod"]["runtime_state"] == "stopped" and by_name["pod"]["tools"] == []
    assert "stopped" in by_name["pod"]["tools_note"]
    assert seam.probed == [("docs",)]  # a listing never starts a server a person stopped


def test_a_long_listing_comes_in_pages(seam):
    for n in range(architect_mcp.SERVER_PAGE + 2):
        connect(seam, f"s{n:02d}")
    first = listing(seam)
    assert len(first["servers"]) == architect_mcp.SERVER_PAGE and first["next_offset"] == architect_mcp.SERVER_PAGE
    rest = listing(seam, offset=first["next_offset"])
    assert len(rest["servers"]) == 2 and rest["next_offset"] is None


def test_state_changes_reach_only_the_tenants_own_servers(seam):
    install(seam, entry(seam), name="pod")
    (row,) = servers(seam)
    assert set_state(seam, "pod", "restart")["runtime"]["state"]
    assert set_state(seam, str(row.id), "stop")["runtime"]["state"] == "stopped"
    assert set_state(seam, "pod", "start")["runtime"]["state"] == "starting"
    assert set_state(seam, "pod", "disable")["server"]["enabled"] is False
    assert set_state(seam, "pod", "enable")["server"]["enabled"] is True
    other, _ = seam.world.tenant_of("bob")
    other_run = seed_architect(seam.world, other)
    for reference in ("pod", str(row.id)):
        refused = architect_mcp.set_mcp_server_state_sync(
            seam.engine, other, reference, "disable", run_id=other_run)
        assert refused["error"]["code"] == "not_found"
    assert [s.enabled for s in servers(seam)] == [True]


def test_state_refusals(seam):
    connect(seam, "docs")
    assert set_state(seam, "docs", "delete")["error"]["code"] == "invalid_action"
    assert set_state(seam, "docs", "start")["error"]["code"] == "conflict"  # a remote server has no pod
    assert set_state(seam, "nothing", "enable")["error"]["code"] == "not_found"
    assert len(servers(seam)) == 1


def test_a_new_server_is_grantable_to_a_draft_in_the_same_run(seam):
    async def allow():
        return await architect_allowlist.approved_for_tenant(
            seam.engine, seam.tenant, registry=ToolRegistry(), allowed_tools=frozenset(),
            settings=SimpleNamespace(allowed_models=SimpleNamespace(
                entries=("test:echo",), allows=lambda p, n: True)))

    assert asyncio.run(allow()).mcp_servers == ()
    connect(seam, "docs")
    allowlist = asyncio.run(allow())
    assert [(s.name, s.tools) for s in allowlist.mcp_servers] == [("docs", ("fetch", "search"))]
    spec = ArchitectAgentSpec(name="Reader", id="reader", instructions="Read.",
                              mcp_tools=[{"server": "docs", "tool": "search"}])
    saved = asyncio.run(architect_tools.save_agent(seam.engine, seam.tenant, spec, allowlist=allowlist))
    assert saved["status"] == "draft", saved
    with seam.engine.connect() as conn:
        draft = conn.execute(
            text("SELECT draft_spec FROM agents WHERE tenant_id = :t AND slug = 'reader'"), {"t": seam.tenant}
        ).scalar_one()
    assert draft["mcp_tools"] == [{"server": "docs", "tool": "search"}]
    assert any("search" in tool for tool in draft["approvals"]["tools"])  # every granted MCP tool asks a person


# ------------------------------------------------------------------------------------------ approval cards


def hosts_named(text: str) -> set[str]:
    """The host of every http(s) address the text names (a host is compared whole, not as a substring)."""
    return {urlsplit(m).hostname or "" for m in re.findall(r"https?://[^\s'\"<>)]+", text)}


def card(seam, tool: str, args: dict[str, Any]) -> str:
    return architect_tools.approval_summary_text(seam.engine, seam.tenant, tool, args)


def test_the_install_card_names_the_package_the_variables_and_the_secrets(seam):
    found = entry(seam)
    text = card(seam, "architect.install_mcp_server", {
        "catalog_name": found.name, "version": "1.2.3", "name": "example",
        "env": {"API_TOKEN": "secret:tok", "REGION": "eu-VALUE"}})
    for part in (found.name, "1.2.3", "@example/mcp-server", "npm", "API_TOKEN", "REGION", "secret:tok", "'example'"):
        assert part in text, (part, text)
    assert "eu-VALUE" not in text


def test_the_install_card_of_a_remote_entry_names_its_url(seam):
    found = entry(seam, packages=[], remotes=[{"type": "streamable-http", "url": URL}])
    text = card(seam, "architect.install_mcp_server", {"catalog_name": found.name, "version": "1.2.3"})
    assert URL in text and "remote" in text


def test_the_install_card_says_when_it_would_be_refused(seam):
    text = card(seam, "architect.install_mcp_server", {"catalog_name": "io.example/none", "version": "1"})
    assert "refused" in text
    found = entry(seam)
    text = card(seam, "architect.install_mcp_server",
                {"catalog_name": found.name, "version": "1.2.3", "env": {"API_TOKEN": "tok-VALUE-999"}})
    assert "refused" in text and "tok-VALUE" not in text


def test_the_connect_card_names_the_url_the_headers_and_the_secrets_it_sends(seam):
    text = card(seam, "architect.connect_mcp_server",
                {"name": "docs", "url": URL, "headers": {"Authorization": "Bearer secret:tok"}})
    for part in ("'docs'", URL, "authorization", "secret:tok"):
        assert part in text.replace("Authorization", "authorization"), (part, text)
    unsafe = card(seam, "architect.connect_mcp_server", {
        "name": "docs", "url": "https://u:pass-VALUE@mcp.example.com/mcp?k=q-VALUE",
        "headers": {"Authorization": "tok-VALUE-999"}})
    assert "VALUE" not in unsafe and "refused" in unsafe
    assert "mcp.example.com" in hosts_named(unsafe)


def test_the_state_card_names_the_server(seam):
    connect(seam, "docs")
    text = card(seam, "architect.set_mcp_server_state", {"server": "docs", "action": "disable"})
    assert "Disable" in text and "'docs'" in text and URL in text
    assert "refused" in card(seam, "architect.set_mcp_server_state", {"server": "nope", "action": "stop"})


def test_the_registry_summaries_are_pure_and_never_show_a_value():
    registry = ToolRegistry()
    architect_tools.register_architect_tools(registry)
    install_text = registry.summary_for("architect.install_mcp_server", {
        "catalog_name": "io.example/x", "version": "1", "env": {"REGION": "eu-VALUE", "T": "secret:tok"}})
    assert "REGION" in install_text and "secret:tok" in install_text and "VALUE" not in install_text
    connect_text = registry.summary_for("architect.connect_mcp_server", {
        "name": "docs", "url": "https://u:pass-VALUE@h.example/mcp", "headers": {"X": "tok-VALUE"}})
    assert "h.example/mcp" in connect_text and "VALUE" not in connect_text
