"""The runner's fake MCP server: free port, calls counted per case header."""

from __future__ import annotations

import asyncio
from urllib.parse import urlparse

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from conformance_runner.fake_mcp import FakeMcp


def client(url: str, case: str) -> Client:
    return Client(StreamableHttpTransport(url, headers={"X-Conformance-Case": case}))


def test_binds_free_port():
    with FakeMcp() as one, FakeMcp() as two:
        assert urlparse(one.url).port not in (None, 0)
        assert urlparse(two.url).port not in (None, 0)
        assert one.url != two.url
        assert one.url.endswith("/mcp") and urlparse(one.url).hostname == "127.0.0.1"


def test_calls_counted_per_case_header():
    async def scenario(fake: FakeMcp) -> None:
        async with client(fake.url, "a") as a, client(fake.url, "b") as b:
            await a.call_tool("create_ticket", {"title": "one"})
            await b.call_tool("create_ticket", {"title": "two"})
            await a.call_tool("create_ticket", {"title": "three"})
            await a.call_tool("lookup", {"order_id": "A1"})

    with FakeMcp() as fake:
        asyncio.run(scenario(fake))
        assert [c["tool"] for c in fake.calls("a")] == ["create_ticket", "create_ticket", "lookup"]
        assert fake.calls("a")[0]["args"] == {"title": "one"}
        assert len(fake.calls("b")) == 1
        assert fake.calls("nobody") == []


def test_lookup_is_annotated_read_only():
    async def scenario(fake: FakeMcp) -> dict[str, bool]:
        async with client(fake.url, "x") as c:
            tools = await c.list_tools()
        return {t.name: bool(t.annotations and t.annotations.read_only_hint) for t in tools}

    with FakeMcp() as fake:
        flags = asyncio.run(scenario(fake))
    assert flags == {"lookup": True, "create_ticket": False, "slow": False}
