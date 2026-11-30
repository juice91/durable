"""A worker process whose `http.request` talks to a recording mock transport instead of the network.

`python -m worker_tests.http_wire_worker`: every request is appended to the file `EAP_TEST_WIRE_LOG` (one
method per line). With `EAP_TEST_WIRE_EXIT` set, the process exits 137 right after the first request was
sent: the outside service has it, and the worker has recorded no result."""

from __future__ import annotations

import os
import sys

import httpx2

from eap_worker import http_tool
from eap_worker.__main__ import main


def _handler(request: httpx2.Request) -> httpx2.Response:
    with open(os.environ["EAP_TEST_WIRE_LOG"], "a", encoding="utf-8") as log:
        log.write(request.method + "\n")
    if os.environ.get("EAP_TEST_WIRE_EXIT"):
        os._exit(137)
    return httpx2.Response(200, json={"ok": True})


http_tool.new_client = lambda policy, timeout_s: httpx2.AsyncClient(transport=httpx2.MockTransport(_handler))

if __name__ == "__main__":
    sys.exit(main())
