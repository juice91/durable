"""A small HTTP and SSE client for the API under test (httpx only, no platform imports)."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from conformance_runner.matchers import SseFrame


class ApiClient:
    def __init__(
        self,
        base_url: str,
        auth_header: str,
        auth_value_for_tenant: Callable[[str], str],
        tenant: str | None = None,
        http: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.auth_header = auth_header
        self.auth_value_for_tenant = auth_value_for_tenant
        self.tenant = tenant
        self._http = http or httpx.Client(timeout=httpx.Timeout(30.0))

    def as_tenant(self, tenant: str) -> ApiClient:
        return ApiClient(self.base_url, self.auth_header, self.auth_value_for_tenant, tenant, self._http)

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = dict(extra or {})
        if self.tenant is not None:
            headers.setdefault(self.auth_header, self.auth_value_for_tenant(self.tenant))
        return headers

    def request(
        self, method: str, path: str, json: Any = None, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        url = path if path.startswith("http") else f"{self.base_url}/{path.lstrip('/')}"
        return self._http.request(method.upper(), url, json=json, headers=self._headers(headers))

    def events(self, run_id: str) -> list[dict[str, Any]]:
        response = self.request("GET", f"/runs/{run_id}/events")
        if response.status_code != 200:
            raise AssertionError(f"GET /runs/{run_id}/events answered {response.status_code}: {response.text[:300]}")
        return [{"seq": e["seq"], "type": e["type"], "data": e.get("data") or {}} for e in response.json()]

    def sse(
        self,
        run_id: str,
        *,
        after_seq: int | None = None,
        last_event_id: int | None = None,
        until_end: bool = True,
        timeout: float = 60,
    ) -> list[SseFrame]:
        """Read `GET /runs/{id}/stream`. With `until_end` the read ends when the server closes the stream (it does
        once the run has ended and every stored event was sent); otherwise it returns what arrived within `timeout`."""
        path = f"/runs/{run_id}/stream" + (f"?after_seq={after_seq}" if after_seq is not None else "")
        headers = {"Accept": "text/event-stream"}
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        frames: list[SseFrame] = []
        deadline = time.monotonic() + timeout
        fields: dict[str, str] = {}

        def flush() -> None:
            if "data" in fields or "event" in fields or "id" in fields:
                payload: dict[str, Any] = {}
                if fields.get("data"):
                    try:
                        loaded = json.loads(fields["data"])
                        payload = loaded if isinstance(loaded, dict) else {"value": loaded}
                    except ValueError:
                        payload = {"raw": fields["data"]}
                frames.append(SseFrame(
                    id=int(fields["id"]) if fields.get("id", "").lstrip("-").isdigit() else None,
                    event=fields.get("event", "message"),
                    data=payload,
                ))
            fields.clear()

        try:
            with self._http.stream(
                "GET", f"{self.base_url}{path}", headers=self._headers(headers),
                timeout=httpx.Timeout(timeout, read=min(timeout, 15.0)),
            ) as response:
                if response.status_code != 200:
                    response.read()
                    raise AssertionError(f"GET {path} answered {response.status_code}: {response.text[:300]}")
                for line in response.iter_lines():
                    if time.monotonic() > deadline:
                        break
                    if line == "":
                        flush()
                    elif line.startswith(":"):
                        continue
                    else:
                        name, _, value = line.partition(":")
                        fields[name] = value[1:] if value.startswith(" ") else value
                else:
                    flush()
                    return frames
        except httpx.ReadTimeout:
            pass
        except httpx.TransportError as exc:
            if until_end:
                raise AssertionError(f"GET {path}: the stream broke ({exc!r}) after {len(frames)} frames") from exc
        if until_end:
            raise AssertionError(f"GET {path}: the stream did not end within {timeout:g} s ({len(frames)} frames)")
        return frames
