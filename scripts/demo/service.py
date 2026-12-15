#!/usr/bin/env python3
"""The outside service of the demo (docs/demo.md): it gives data, takes results and counts every request. Standard
library only. It runs in a container of its own and is published nowhere.

    service.py                  serve on port 8080
    service.py counts           print what was asked for so far, as JSON ({"POST /results/x": 1})
    service.py received PATH    print the bodies posted to PATH, as a JSON list
    service.py hold PATH        keep the next GET of PATH waiting (once), so that the worker can be killed inside it

A POST below /lossy/ is read, counted and then dropped without an answer: the lost answer."""

from __future__ import annotations

import json
import socket
import sys
import threading
import urllib.request
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8080
HOLD_SECONDS = 120
MAX_BODY_BYTES = 64 * 1024

ORDERS = [
    {"id": "A-1001", "item": "standing desk", "amount": 420},
    {"id": "A-1002", "item": "monitor arm", "amount": 95},
]
BUDGET = {"limit": 600}


class Service(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], hold_seconds: float = HOLD_SECONDS) -> None:
        super().__init__(address, Handler)
        self.hold_seconds = hold_seconds
        self.lock = threading.Lock()
        self.counts: Counter[str] = Counter()
        self.posted: dict[str, list[object]] = {}
        self.held: set[str] = set()
        self.release = threading.Event()


class Handler(BaseHTTPRequestHandler):
    server: Service

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the base class names it
        pass

    def _answer(self, status: int, value: object) -> None:
        body = json.dumps(value).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:  # the caller is gone (the worker was killed while it waited)
            self.close_connection = True

    def _body(self) -> object:
        length = min(int(self.headers.get("Content-Length") or 0), MAX_BODY_BYTES)
        raw = self.rfile.read(length)
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return raw.decode("utf-8", "replace")

    def do_GET(self) -> None:  # noqa: N802 - the base class names it
        server = self.server
        if self.path == "/health":
            return self._answer(200, {"ok": True})
        if self.path == "/_demo/counts":
            with server.lock:
                return self._answer(200, dict(server.counts))
        if self.path.startswith("/_demo/received"):
            with server.lock:
                return self._answer(200, server.posted.get(self.path.removeprefix("/_demo/received"), []))
        value = {"/orders": ORDERS, "/budget": BUDGET}.get("/" + self.path.split("/")[1])
        if value is None:
            return self._answer(404, {"error": "not found"})
        with server.lock:
            server.counts[f"GET {self.path}"] += 1
            hold = self.path in server.held
            server.held.discard(self.path)
        if hold:
            server.release.wait(server.hold_seconds)
        self._answer(200, value)

    def do_POST(self) -> None:  # noqa: N802
        server = self.server
        body = self._body()
        if self.path == "/_demo/hold":
            with server.lock:
                server.held.add(str(body["path"]))  # type: ignore[index]
            return self._answer(200, {"ok": True})
        if not self.path.startswith(("/results/", "/lossy/")):
            return self._answer(404, {"error": "not found"})
        with server.lock:
            server.counts[f"POST {self.path}"] += 1
            server.posted.setdefault(self.path, []).append(body)
        if self.path.startswith("/lossy/"):
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return None
        self._answer(201, {"received": True})


def _control(path: str, body: dict | None = None) -> str:
    data = None if body is None else json.dumps(body).encode()
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", data=data, timeout=10) as response:
        return response.read().decode()


def main(argv: list[str]) -> int:
    if not argv:
        Service(("0.0.0.0", PORT)).serve_forever()
    elif argv == ["counts"]:
        print(_control("/_demo/counts"))
    elif len(argv) == 2 and argv[0] == "received":
        print(_control("/_demo/received" + argv[1]))
    elif len(argv) == 2 and argv[0] == "hold":
        _control("/_demo/hold", {"path": argv[1]})
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
