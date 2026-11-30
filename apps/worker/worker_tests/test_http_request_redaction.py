"""`http.request` redaction and secret scope: every way the tool can answer redacts a secret the server
sends back, and a hop to another host carries nothing that holds a secret. Same no-network setup as
test_http_request_tool."""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import quote, quote_plus

import httpx2
import pytest
from pydantic import ValidationError

from eap_observability import install_log_url_redaction
from eap_schemas.tools import HttpRequestInput
from eap_secrets.outbound import OutboundPolicy
from eap_worker import guarded_call, http_tool

from worker_tests.test_http_request_tool import PNG, SECRETS, call, source, sync, wire  # noqa: F401  (the fixture)

SECRET = "FAKE-echoed-value-7d31a9c4"
SPACED = "FAKE phrase/with spaces 55e0"
HOME = "https://api.example.com/v1/x"
OTHER = "https://other.example.com/next"


@pytest.fixture(autouse=True)
def _wired(wire, monkeypatch):  # noqa: F811
    async def resolver(host: str, port: int) -> list[str]:
        return ["10.0.0.1"] if host.startswith("private.") else ["1.2.3.4"]

    monkeypatch.setattr(http_tool, "outbound_policy", lambda: OutboundPolicy(resolver=resolver))
    monkeypatch.setattr(
        guarded_call, "secret_lookup", lambda engine, tenant_id: {**SECRETS, "echo": SECRET, "spaced": SPACED}.get
    )


async def send(**kw: Any) -> dict[str, Any]:
    return await call(**{"headers": {"X-Key": "secret:echo"}, **kw})


def echoing(status: int = 200, kind: str = "json", location: str | None = None, **headers: str) -> httpx2.Response:
    """An answer that repeats the secret everywhere a server can put it."""
    sent = {"x-request-id": f"id-{SECRET}", "ratelimit-policy": SECRET, **headers}
    if location is not None:
        sent["location"] = location
    bodies = {
        "json": ("application/json", json.dumps({"seen": SECRET, "items": [{"title": SECRET}], SECRET: "k"})),
        "text": ("text/plain", f"seen {SECRET} " * 200),
        "html": ("text/html", f"<html><head><title>{SECRET}</title></head><body><article><p>"
                              + (f"Seen {SECRET} in this readable paragraph. " * 20) + "</p></article></body></html>"),
        "rss": ("application/rss+xml", '<?xml version="1.0"?><rss version="2.0"><channel><title>c</title><item>'
                                       f"<title>{SECRET}</title><link>https://example.com/{SECRET}</link>"
                                       f"<description>{SECRET}</description></item></channel></rss>"),
    }
    content_type, body = bodies[kind]
    return httpx2.Response(status, content=body.encode(), headers={"content-type": content_type, **sent})


def chain(wire, *answers: Any) -> None:  # noqa: F811
    """The n-th request gets the n-th answer (the last one repeats)."""

    def answer(request: httpx2.Request) -> Any:
        step = answers[min(len(wire.requests), len(answers)) - 1]
        return step(request) if callable(step) else step

    wire.answer = answer


def hop(location: str, status: int = 302) -> httpx2.Response:
    return echoing(status, location=location)


# ------------------------------------------------------------------------------- every exit redacts

QUERY = {"expression": "items[].title"}
MODES: dict[str, tuple[dict[str, Any], str, int]] = {
    "json": ({}, "json", 200),
    "json with dropped paths": ({"drop_response_paths": ["/items"]}, "json", 200),
    "text": ({}, "text", 200),
    "truncated text": ({"max_response_bytes": 40}, "text", 200),
    "json too large": ({"max_response_bytes": 10}, "json", 200),
    "response_query": ({"response_query": QUERY}, "json", 200),
    "response_query not json": ({"response_query": QUERY}, "text", 200),
    "response_query bad expression": ({"response_query": {"expression": "items["}}, "json", 200),
    "extract_html": ({"extract_html": {"mode": "article"}}, "html", 200),
    "parse_feed": ({"parse_feed": {}}, "rss", 200),
    "reducer too large": ({"parse_feed": {}, "max_response_bytes": 10}, "rss", 200),
    "reducer fallback on non-2xx": ({"response_query": QUERY}, "text", 500),
}
ROUTES: dict[str, tuple[int, list[str]]] = {
    "single request": (0, []),
    "redirects enabled, none sent": (2, []),
    "after a redirect": (2, [f"/next?echo={SECRET}"]),
    "after two redirects": (2, [f"/a/{SECRET}", f"/b?echo={quote(SECRET)}"]),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("route", ROUTES)
@sync
async def test_every_answer_is_redacted(wire, route, mode):  # noqa: F811
    max_redirects, locations = ROUTES[route]
    args, kind, status = MODES[mode]
    chain(wire, *[hop(location) for location in locations], echoing(status, kind))
    result = await send(max_redirects=max_redirects, **args)
    assert len(wire.requests) == len(locations) + 1
    assert SECRET.lower() not in json.dumps(result).lower(), result


EXITS: dict[str, tuple[int, list[Any]]] = {
    "3xx returned as-is": (0, [hop(f"{HOME}?echo={SECRET}")]),
    "3xx without a location": (2, [echoing(302)]),
    "3xx without a location after a hop": (2, [hop(f"/next?echo={SECRET}"), echoing(302)]),
    "location that is not a url": (2, [hop(f"/next?echo={SECRET}"), hop(f"https://[{SECRET}")]),
    "location that is not https": (2, [hop(f"/next?echo={SECRET}"), hop(f"http://api.example.com/{SECRET}")]),
    "location without a host": (2, [hop(f"/next?echo={SECRET}"), hop(f"https:///{SECRET}")]),
    "limit reached": (1, [hop(f"/next?echo={SECRET}"), hop(f"/again?echo={SECRET}")]),
    "address refused": (2, [hop(f"/next?echo={SECRET}"), hop(f"https://private.example.com/{SECRET}")]),
    "host not allowed": (2, [hop(f"/next?echo={SECRET}"), hop(f"https://evil.example.com/?echo={SECRET}")]),
    "failure on a later hop": (2, [hop(f"/next?echo={SECRET}"), httpx2.ConnectError(f"refused {SECRET}")]),
    "timeout on a later hop": (2, [hop(f"/next?echo={SECRET}"), httpx2.ConnectTimeout(f"slow {SECRET}")]),
    "failure on the first request": (0, [httpx2.ConnectError(f"refused {SECRET}")]),
}


@pytest.mark.parametrize("exit_name", EXITS)
@sync
async def test_every_early_exit_is_redacted(wire, exit_name):  # noqa: F811
    max_redirects, answers = EXITS[exit_name]
    chain(wire, *answers)
    result = await send(max_redirects=max_redirects)
    assert SECRET.lower() not in json.dumps(result).lower(), result


@pytest.mark.parametrize("encode", [str, quote, quote_plus, lambda v: quote(v, safe="")])
@sync
async def test_a_recorded_url_is_redacted_however_it_is_encoded(wire, encode):  # noqa: F811
    chain(wire, httpx2.Response(302, headers={"location": f"/next?echo={encode(SPACED)}"}),
          httpx2.Response(302, headers={"location": f"/last?echo={encode(SPACED)}"}))
    result = await call(headers={"X-Key": "secret:spaced"}, max_redirects=1)
    dumped = json.dumps(result)
    assert "phrase" not in dumped and "55e0" not in dumped, result
    assert "[REDACTED]" in result["headers"]["location"] and "[REDACTED]" in result["redirected_from"][1]


@pytest.mark.parametrize("name", ["x-request-id", "location"])
@sync
async def test_a_long_response_header_is_redacted_before_it_is_cut(wire, name):  # noqa: F811
    value = "p" * (http_tool.MAX_HEADER_VALUE_CHARS - 12) + SECRET
    chain(wire, httpx2.Response(200, json={}, headers={name: value}))
    result = await send()
    assert "FAKE" not in result["headers"][name] and len(result["headers"][name]) <= http_tool.MAX_HEADER_VALUE_CHARS


# ------------------------------------------------------------------------------- a hop to another host

ELSEWHERE: dict[str, Any] = {"redirect_allowed_hosts": ["other.example.com"]}

SECRET_ARGS: dict[str, Any] = {
    "headers": {"X-Key": "secret:echo", "X-Embedded": "Token secret:echo", "Authorization": "Basic fake",
                "Cookie": "a=b", "X-Plain": "kept"},
    "query": {"token": "secret:echo", "page": "2"},
}


@pytest.mark.parametrize("body", [{"json": {"a": [{"k": "secret:echo"}]}}, {"body": "secret:echo"}])
@pytest.mark.parametrize("status", [307, 308])
@sync
async def test_a_cross_host_hop_carries_nothing_that_holds_a_secret(wire, status, body):  # noqa: F811
    chain(wire, hop(OTHER, status), httpx2.Response(200, json={"ok": True}))
    result = await call(method="POST", max_redirects=1, **SECRET_ARGS, **ELSEWHERE, **body)
    assert result["redirected_from"] == [HOME, OTHER]
    first, second = wire.requests
    assert first.headers["x-key"] == SECRET and first.url.params["token"] == SECRET and SECRET.encode() in first.content
    assert second.method == "POST" and second.content == b""
    for name in ("x-key", "x-embedded", "authorization", "cookie"):
        assert name not in second.headers
    assert second.headers["x-plain"] == "kept" and dict(second.url.params) == {"page": "2"}
    assert SECRET not in str(second.url) and all(SECRET not in v for v in second.headers.values())


@sync
async def test_a_cross_host_hop_keeps_a_body_and_query_without_secrets(wire):  # noqa: F811
    chain(wire, hop(f"{OTHER}?from=server", 307), httpx2.Response(200, json={"ok": True}))
    await call(method="POST", json={"a": 1}, headers={"X-Key": "secret:echo"}, max_redirects=1, **ELSEWHERE)
    second = wire.requests[1]
    assert json.loads(second.content) == {"a": 1} and second.url.params["from"] == "server"


@sync
async def test_when_every_query_parameter_holds_a_secret_the_location_query_stays(wire):  # noqa: F811
    chain(wire, hop(f"{OTHER}?from=server"), httpx2.Response(200, json={"ok": True}))
    await call(query={"token": "secret:echo"}, max_redirects=1, **ELSEWHERE)
    assert dict(wire.requests[1].url.params) == {"from": "server"}


@sync
async def test_what_was_removed_stays_removed_on_the_way_back(wire):  # noqa: F811
    chain(wire, hop(OTHER, 307), hop(HOME, 307), httpx2.Response(200, json={"ok": True}))
    await call(method="POST", body="secret:echo", max_redirects=2, **SECRET_ARGS, **ELSEWHERE)
    third = wire.requests[2]
    assert "x-key" not in third.headers and "token" not in third.url.params and third.content == b""


@sync
async def test_a_same_host_hop_keeps_the_request(wire):  # noqa: F811
    chain(wire, hop("/next", 307), httpx2.Response(200, json={"ok": True}))
    await call(method="POST", body="secret:echo", max_redirects=1, **SECRET_ARGS)
    second = wire.requests[1]
    assert second.headers["x-key"] == SECRET and second.url.params["token"] == SECRET
    assert second.content == SECRET.encode()


@pytest.mark.parametrize("location", [f"{OTHER}?echo={SECRET}", f"{OTHER}/{SECRET}", f"{OTHER}?e={quote_plus(SECRET)}"])
@sync
async def test_a_cross_host_location_holding_a_secret_is_not_followed(wire, location):  # noqa: F811
    chain(wire, hop(location), httpx2.Response(200, json={"ok": True}))
    result = await send(max_redirects=1, **ELSEWHERE)
    assert result["error"]["code"] == "redirect_refused" and len(wire.requests) == 1
    assert SECRET not in json.dumps(result)


# ------------------------------------------------------------------------------- another port is another host

PORT = "https://api.example.com:8443/next"


@pytest.mark.parametrize("location", [PORT, "https://api.example.com:80/next"])
@sync
async def test_another_port_needs_the_host_to_be_listed(wire, location):  # noqa: F811
    chain(wire, hop(location), httpx2.Response(200, json={"ok": True}))
    result = await send(max_redirects=1)
    assert result["error"]["message"] == "redirect host not allowed" and len(wire.requests) == 1


@sync
async def test_a_hop_to_another_port_carries_nothing_that_holds_a_secret(wire):  # noqa: F811
    chain(wire, hop(PORT, 307), httpx2.Response(200, json={"ok": True}))
    await call(method="POST", body="secret:echo", max_redirects=1,
               redirect_allowed_hosts=["api.example.com"], **SECRET_ARGS)
    second = wire.requests[1]
    assert second.url.port == 8443 and second.content == b""
    for name in ("x-key", "x-embedded", "authorization", "cookie"):
        assert name not in second.headers
    assert dict(second.url.params) == {"page": "2"}


@sync
async def test_a_location_holding_a_secret_is_not_followed_to_another_port(wire):  # noqa: F811
    chain(wire, hop(f"{PORT}?echo={SECRET}"), httpx2.Response(200, json={"ok": True}))
    result = await send(max_redirects=1, redirect_allowed_hosts=["api.example.com"])
    assert result["error"]["code"] == "redirect_refused" and len(wire.requests) == 1


@sync
async def test_the_default_port_written_out_is_the_same_host(wire):  # noqa: F811
    chain(wire, hop("https://api.example.com:443/next"), httpx2.Response(200, json={"ok": True}))
    result = await send(max_redirects=1)
    assert result["status"] == 200 and wire.requests[1].headers["x-key"] == SECRET


@pytest.mark.parametrize("location", [PORT, OTHER])
@sync
async def test_cookies_the_server_set_do_not_go_to_another_host(wire, location):  # noqa: F811
    first = httpx2.Response(307, headers={"location": location, "set-cookie": f"s={SECRET}; Domain=example.com; Path=/"})
    chain(wire, first, httpx2.Response(200, json={"ok": True}))
    await send(max_redirects=1, redirect_allowed_hosts=["api.example.com", "other.example.com"])
    assert "cookie" not in wire.requests[1].headers


# ------------------------------------------------------------------------------- numbers and logs

DIGITS = "55120987341266"


@pytest.mark.parametrize("args", [{}, {"response_query": {"expression": "{n: n, list: list}"}},
                                  {"max_redirects": 1}])
@sync
async def test_a_secret_echoed_as_a_number_is_redacted(wire, monkeypatch, args):  # noqa: F811
    monkeypatch.setattr(guarded_call, "secret_lookup", lambda engine, tenant_id: {"pin": DIGITS}.get)
    wire.answer = lambda r: httpx2.Response(
        200, content=f'{{"n": {DIGITS}, "list": [{DIGITS}, 7]}}', headers={"content-type": "application/json"})
    result = await call(headers={"X-Pin": "secret:pin"}, **args)
    assert result["json"] == {"n": "[REDACTED]", "list": ["[REDACTED]", 7]}


@pytest.mark.parametrize("max_redirects", [0, 1])
@sync
async def test_no_log_record_holds_a_secret_from_the_query(wire, caplog, max_redirects):  # noqa: F811
    before = logging.getLogRecordFactory()
    install_log_url_redaction()
    try:
        caplog.set_level(logging.DEBUG)
        chain(wire, *([hop("/next?again=" + SECRET)] if max_redirects else []), httpx2.Response(200, json={"ok": True}))
        result = await call(query={"token": "secret:echo"}, max_redirects=max_redirects)
    finally:
        logging.setLogRecordFactory(before)
    assert result["status"] == 200 and wire.requests[0].url.params["token"] == SECRET
    formatter = logging.Formatter("%(message)s")
    lines = [formatter.format(record) for record in caplog.records]
    assert len([line for line in lines if "HTTP Request: GET https://api.example.com/" in line]) == max_redirects + 1
    assert SECRET not in "\n".join(lines)


# ------------------------------------------------------------------------------- which hosts a hop may go to


@pytest.mark.parametrize("hosts", [["other.example.com"], [" OTHER.Example.com "]])
@sync
async def test_redirect_allowed_hosts_names_the_other_hosts_a_hop_may_go_to(wire, hosts):  # noqa: F811
    chain(wire, hop(OTHER), httpx2.Response(200, json={"ok": True}))
    result = await call(max_redirects=1, redirect_allowed_hosts=hosts)
    assert result["status"] == 200 and result["redirected_from"] == [HOME, OTHER]


@sync
async def test_the_html_link_filter_does_not_allow_a_redirect(wire):  # noqa: F811
    chain(wire, hop(OTHER), httpx2.Response(200, json={"ok": True}))
    result = await call(max_redirects=1, extract_html={"mode": "article", "allowed_hosts": ["other.example.com"]})
    assert result["error"]["message"] == "redirect host not allowed" and len(wire.requests) == 1


def test_redirect_allowed_hosts_is_a_bounded_list_of_host_names():
    base = {"method": "GET", "url": HOME}
    assert HttpRequestInput.model_validate(base).redirect_allowed_hosts is None
    HttpRequestInput.model_validate({**base, "redirect_allowed_hosts": ["a.example"] * 20})
    for bad in (["a.example"] * 21, [""], ["a" * 254], "a.example"):
        with pytest.raises(ValidationError):
            HttpRequestInput.model_validate({**base, "redirect_allowed_hosts": bad})


# ------------------------------------------------------------------------------- body_from_url with redirects


@pytest.mark.parametrize("max_redirects", [1, 3])
@pytest.mark.parametrize("target", ["https://bsky.example/again", OTHER])
@sync
async def test_body_from_url_is_sent_when_redirects_are_enabled(wire, max_redirects, target):  # noqa: F811
    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "cdn.example.com":
            return httpx2.Response(200, content=PNG, headers={"content-type": "image/png"})
        if request.url.path == "/upload":
            return httpx2.Response(307, headers={"location": target})
        return echoing(200, "html")

    wire.answer = answer
    result = await call(method="POST", url="https://bsky.example/upload", body_from_url=source(),
                        max_redirects=max_redirects, **ELSEWHERE)
    assert result["status"] == 200
    _, first, second = wire.requests
    assert first.content == PNG and second.content == PNG
    assert first.headers["content-type"] == second.headers["content-type"] == "image/png"
