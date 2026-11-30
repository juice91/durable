"""The direct MCP tool call returns a redacted, bounded result, also at the cut of an oversized one."""

from __future__ import annotations

from types import SimpleNamespace

import anyio
import fastmcp
import pytest

from eap_api.mcp_servers import connection
from eap_secrets.outbound import OutboundPolicy

LIMIT = 100_000  # characters of a returned result
# Obviously fake, and longer than 256 characters.
LONG = "FAKE-" + "".join(f"{i:04x}" for i in range(150))


@pytest.mark.parametrize("back", [10, 100, 400])
def test_a_long_header_value_straddling_the_cut_never_appears_partly(monkeypatch, back):
    head = '{"t": "'  # the encoded result starts with these characters
    text = "y" * (LIMIT - len(head) - back) + LONG + "z" * LIMIT

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def call_tool_mcp(self, tool, arguments):
            return SimpleNamespace(is_error=False, structured_content={"t": text}, content=[])

    monkeypatch.setattr(fastmcp, "Client", FakeClient)
    monkeypatch.setattr(OutboundPolicy, "check_url", lambda self, url: None)

    result = anyio.run(
        connection.call_server_tool,
        "https://mcp.example.com/mcp", {"X-Api-Key": LONG}, OutboundPolicy(), 5.0, "echo", {},
    )

    assert result.status == "ok" and result.content["truncated"] is True
    returned = result.content["text"]
    assert len(returned) <= LIMIT
    assert LONG[:8] not in returned
