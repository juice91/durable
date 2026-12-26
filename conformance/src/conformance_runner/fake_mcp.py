"""The suite's fake MCP server: FastMCP over Streamable HTTP, started on a free port in a background thread.

Each case registers the server with its own `X-Conformance-Case` header; calls are counted per header value, so
cases that run at the same time do not mix their counts. Tools:

- `lookup(order_id)`: read-only (annotated `readOnlyHint`);
- `create_ticket(title)`: changes something (no annotation);
- `slow(seconds)`: sleeps up to 30 s.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import uvicorn

CASE_HEADER = "X-Conformance-Case"


class FakeMcp:
    def __init__(self) -> None:
        from fastmcp import FastMCP
        from fastmcp.server.dependencies import get_http_headers

        self._lock = threading.Lock()
        self._calls: dict[str, list[dict[str, Any]]] = {}
        self.url = ""
        self.port = 0

        def record(tool: str, args: dict[str, Any]) -> int:
            """Count one call for the case named by the request header; returns that case's call number."""
            case = get_http_headers(include_all=True).get(CASE_HEADER.lower(), "")
            with self._lock:
                calls = self._calls.setdefault(case, [])
                calls.append({"tool": tool, "args": args})
                return len(calls)

        mcp = FastMCP("conformance-fake")

        @mcp.tool(annotations={"readOnlyHint": True})
        def lookup(order_id: str) -> dict[str, str]:
            """Look up an order's status."""
            record("lookup", {"order_id": order_id})
            return {"order_id": order_id, "status": "shipped"}

        @mcp.tool
        def create_ticket(title: str) -> dict[str, str]:
            """Open a ticket (changes something)."""
            number = record("create_ticket", {"title": title})
            return {"ticket_id": f"T-{number}"}

        @mcp.tool
        def slow(seconds: float = 1.0) -> dict[str, float]:
            """Sleep, at most 30 s."""
            record("slow", {"seconds": seconds})
            time.sleep(max(0.0, min(float(seconds), 30.0)))
            return {"slept": min(float(seconds), 30.0)}

        self._server = uvicorn.Server(
            uvicorn.Config(mcp.http_app(path="/mcp"), host="127.0.0.1", port=0, log_level="warning")
        )
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        from fastmcp.telemetry import suppress_fastmcp_telemetry

        with suppress_fastmcp_telemetry():
            self._server.run()

    def calls(self, case_run_id: str) -> list[dict[str, Any]]:
        """The calls made with header X-Conformance-Case == case_run_id, as [{tool, args}]."""
        with self._lock:
            return list(self._calls.get(case_run_id, []))

    def __enter__(self) -> FakeMcp:
        self._thread.start()
        deadline = time.monotonic() + 15
        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("the fake MCP server did not start")
            time.sleep(0.02)
        self.port = self._server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)
