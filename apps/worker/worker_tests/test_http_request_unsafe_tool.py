"""`http.request_unsafe` (eap_worker.http_tool): http.request's implementation with another reach. Only the hosts in
EAP_HTTP_UNSAFE_ALLOW_HOSTS, over http or https, whatever their address. No network: a mock transport answers, a fake
resolver stands in for DNS."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import pytest

from eap_runtime import ToolRegistry
from eap_secrets.outbound import OutboundPolicy
from eap_worker import http_tool
from eap_worker.guarded_call import guarded_agent_call
from eap_worker.http_tool import http_request_unsafe
from worker_tests.test_http_request_tool import CTX, PNG, POLICY, SECRETS, Wire, call, sync, wire  # noqa: F401

ENV = "EAP_HTTP_UNSAFE_ALLOW_HOSTS"
HOST = "erp.test.svc"
URL = f"http://{HOST}:8069/json/2/x"


@pytest.fixture
def erp(wire, monkeypatch) -> Wire:  # noqa: F811
    """The operator lists HOST (resolving to a private address); the REAL policy, a mock wire."""
    monkeypatch.setenv(ENV, f"{HOST},files.test.svc")
    real = http_tool.unsafe_outbound_policy

    def policy() -> OutboundPolicy:
        found = real()
        found._resolver = _private
        return found

    monkeypatch.setattr(http_tool, "unsafe_outbound_policy", policy)
    monkeypatch.setattr(http_tool, "outbound_policy", lambda: OutboundPolicy(resolver=_private))
    return wire


async def _private(host: str, port: int) -> list[str]:
    return ["10.1.2.3"]


async def unsafe(**kw: Any) -> dict[str, Any]:
    return await guarded_agent_call(
        CTX, POLICY, {"method": "GET", "url": URL, **kw}, lambda args: http_request_unsafe(CTX, **args),
    )


def test_it_registers_with_http_requests_signature():
    registry = ToolRegistry()
    http_tool.register_http_tool(registry)  # raises when a signature and its declaration differ
    assert {"http.request", "http.request_unsafe"} <= set(registry.tool_ids())
    assert registry.summary_for("http.request_unsafe", {"method": "POST", "url": URL}) == f"POST {HOST}:8069/json/2/x"


@sync
async def test_a_listed_host_over_http_is_sent_and_its_secret_redacted(erp):
    erp.answer = lambda r: httpx2.Response(200, json={"auth": r.headers["authorization"], "drop": 1, "keep": 2})
    result = await unsafe(method="POST", headers={"Authorization": "Bearer secret:api-key"}, json={"a": 1},
                          drop_response_paths=["/drop"])
    (request,) = erp.requests
    assert str(request.url) == URL and request.headers["authorization"] == f"Bearer {SECRETS['api-key']}"
    assert result["status"] == 200 and result["json"] == {"auth": "Bearer [REDACTED]", "keep": 2}
    reduced = await unsafe(headers={"Authorization": "x"}, response_query={"expression": "keep"})
    assert reduced["json"] == 2 and reduced["reduced"]["kind"] == "response_query"


@pytest.mark.parametrize("url", [
    "http://api.example.com/x", "https://api.example.com/x", f"http://sub.{HOST}/x", "http://10.1.2.3/x",
    "http://169.254.169.254/latest/meta-data",
])
@sync
async def test_any_other_host_is_host_not_allowed_and_nothing_is_sent(erp, url):
    result = await unsafe(url=url)
    assert result["error"]["code"] == "host_not_allowed" and ENV in result["error"]["message"]
    assert url not in json.dumps(result) and erp.requests == []


@pytest.mark.parametrize("url", [f"ftp://{HOST}/x", f"//{HOST}/x", f"http://user:pw@{HOST}/x"])
@sync
async def test_other_url_shapes_are_refused_by_the_policy(erp, url):
    assert (await unsafe(url=url))["error"]["code"] == "outbound_blocked"
    assert erp.requests == []


@sync
async def test_the_dev_allowlist_of_mcp_does_not_open_it(erp, monkeypatch):
    monkeypatch.setenv("EAP_MCP_DEV_ALLOW_HOSTS", "api.example.com")
    assert (await unsafe(url="http://api.example.com/x"))["error"]["code"] == "host_not_allowed"


@sync
async def test_without_the_setting_nothing_is_reachable(wire, monkeypatch):  # noqa: F811
    monkeypatch.delenv(ENV, raising=False)
    assert (await unsafe())["error"]["code"] == "host_not_allowed"
    assert wire.requests == []


@sync
async def test_http_request_stays_strict_for_a_listed_host(erp):
    assert (await call(url=URL))["error"]["code"] == "url_not_https"


@sync
async def test_a_redirect_on_a_listed_host_is_followed_over_http(erp):
    erp.answer = lambda r: (httpx2.Response(307, headers={"location": f"http://{HOST}:8069/b"})
                            if r.url.path != "/b" else httpx2.Response(200, json={"ok": True}))
    result = await unsafe(headers={"Authorization": "Bearer secret:api-key"}, max_redirects=1)
    assert result["status"] == 200 and erp.requests[1].headers["authorization"] == f"Bearer {SECRETS['api-key']}"


@pytest.mark.parametrize("location", ["http://api.example.com/b", "https://api.example.com/b", "http://10.1.2.3/b"])
@sync
async def test_a_redirect_off_the_list_is_refused_even_when_the_call_allows_the_host(erp, location):
    erp.answer = lambda r: httpx2.Response(302, headers={"location": location})
    result = await unsafe(max_redirects=2, redirect_allowed_hosts=["api.example.com", "10.1.2.3"])
    assert result["status"] == 302 and result["error"]["code"] == "host_not_allowed"
    assert len(erp.requests) == 1


@sync
async def test_a_redirect_to_another_listed_host_needs_the_call_to_allow_it_and_drops_credentials(erp):
    erp.answer = lambda r: (httpx2.Response(307, headers={"location": "http://files.test.svc/b"})
                            if r.url.host == HOST else httpx2.Response(200, json={"ok": True}))
    args: dict[str, Any] = {"headers": {"Authorization": "Bearer secret:api-key"}, "max_redirects": 1}
    assert (await unsafe(**args))["error"]["code"] == "redirect_refused"
    followed = await unsafe(**args, redirect_allowed_hosts=["files.test.svc"])
    assert followed["status"] == 200 and "authorization" not in erp.requests[-1].headers


@sync
async def test_a_redirect_from_https_down_to_http_counts_as_another_host(erp):
    erp.answer = lambda r: (httpx2.Response(307, headers={"location": f"http://{HOST}:8069/b"})
                            if r.url.scheme == "https" else httpx2.Response(200, json={"ok": True}))
    args: dict[str, Any] = {"url": f"https://{HOST}:8069/a", "headers": {"Authorization": "Bearer secret:api-key"},
                            "max_redirects": 1}
    assert (await unsafe(**args))["error"]["code"] == "redirect_refused"
    assert (await unsafe(**args, redirect_allowed_hosts=[HOST]))["status"] == 200
    assert "authorization" not in erp.requests[-1].headers


@sync
async def test_body_from_url_comes_from_a_listed_host_only(erp):
    erp.answer = lambda r: (httpx2.Response(200, content=PNG, headers={"content-type": "image/png"})
                            if r.url.host == "files.test.svc" else httpx2.Response(200, json={"n": len(r.content)}))
    sent = await unsafe(method="POST", body_from_url={"url": "http://files.test.svc/a.png", "allowed_hosts": ["files.test.svc"]})
    assert sent["json"] == {"n": len(PNG)}
    off = await unsafe(method="POST", body_from_url={"url": "https://cdn.example.com/a.png", "allowed_hosts": ["cdn.example.com"]})
    assert off["error"]["code"] == "host_not_allowed"
    unlisted = await unsafe(method="POST", body_from_url={"url": "http://files.test.svc/a.png", "allowed_hosts": [HOST]})
    assert unlisted["error"]["code"] == "body_source_rejected"
    assert len(erp.requests) == 2
