"""`http.request` when the answer is lost (eap_worker.http_tool): a write that may have been sent and got no
complete answer raises SideEffectOutcomeUnknown; a failure before anything was sent, and every failure of a GET,
is an ordinary error object. Real sockets through the real guarded transport: the unsafe tool may reach
127.0.0.1, and both tools share the sending code."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import httpcore2
import httpx2
import pytest

from eap_runtime import InMemorySideEffectStore, SideEffectOutcomeUnknown
from eap_schemas.tools import TOOL_DECLARATIONS
from eap_worker import guarded_call, http_tool
from eap_worker.guarded_call import guarded_agent_call
from eap_worker.http_tool import http_request_unsafe
from worker_tests.lost_answer_server import CLOSE, HALF, NOT_TLS, SILENT, LostServer, answer, refusing_port
from worker_tests.test_http_request_tool import sync

FAKE = "FAKE-lost-answer-credential-7a2e"
POLICY = guarded_call.ToolPolicy.of
DECLARATION = TOOL_DECLARATIONS["http.request_unsafe"]
WRITES = ["POST", "PUT", "PATCH", "DELETE"]
LOST = {"silent": SILENT, "close": CLOSE, "half": HALF}


@pytest.fixture(autouse=True)
def _reach(monkeypatch):
    monkeypatch.setenv("EAP_HTTP_UNSAFE_ALLOW_HOSTS", "127.0.0.1")
    monkeypatch.setattr(guarded_call, "secret_lookup", lambda engine, tenant_id: {"token": FAKE}.get)


def ctx(**deps: Any) -> Any:
    return SimpleNamespace(deps=SimpleNamespace(tenant_id="t1", **deps), tool_call_id="call-1", run_step=1)


async def call(url: str, method: str = "POST", context: Any = None, **arguments: Any) -> dict[str, Any]:
    context = context or ctx()
    policy = guarded_call.ToolPolicy(
        side_effect=True, secrets=DECLARATION.secret_args, repeatable_when=DECLARATION.repeatable_when
    )
    return await guarded_agent_call(
        context, policy, {"method": method, "url": url, "timeout_s": 1, **arguments},
        lambda args: http_request_unsafe(context, **args),
    )


# ------------------------------------------------------------------------------- sent, no answer


@pytest.mark.parametrize("lost", LOST)
@pytest.mark.parametrize("method", WRITES)
@sync
async def test_a_write_whose_answer_is_lost_raises(method, lost):
    with LostServer(LOST[lost]) as server:
        with pytest.raises(SideEffectOutcomeUnknown):
            await call(server.url(), method, json={"a": 1})
        assert server.requests == [(method, "/x")]


@pytest.mark.parametrize(("lost", "code"), [
    ("silent", "http_timeout"), ("close", "http_connect_failed"), ("half", "http_connect_failed"),
])
@sync
async def test_a_get_whose_answer_is_lost_is_an_error_object(lost, code):
    with LostServer(LOST[lost]) as server:
        assert (await call(server.url(), "GET"))["error"]["code"] == code


@sync
async def test_the_exception_holds_no_url_header_or_secret(caplog):
    caplog.set_level(logging.WARNING, "eap_worker.http_tool")
    with LostServer(CLOSE) as server:
        with pytest.raises(SideEffectOutcomeUnknown) as raised:
            await call(server.url("private-path"), headers={"Authorization": "Bearer secret:token"})
    error = raised.value
    assert error.__context__ is None or isinstance(error.__context__, SideEffectOutcomeUnknown)
    assert error.__cause__ is None
    lines = [r.getMessage() for r in caplog.records if r.name == "eap_worker.http_tool"]
    assert len(lines) == 1 and "sent=True" in lines[0]
    for text in (str(error), repr(error), lines[0]):
        assert FAKE not in text and "private-path" not in text and "127.0.0.1" not in text


@sync
async def test_a_call_without_a_ledger_still_raises():
    """An agent run recorded before `guarded_calls`: the key is the one such a run uses."""
    with LostServer(CLOSE) as server:
        with pytest.raises(SideEffectOutcomeUnknown) as raised:
            await call(server.url(), context=ctx(run_id="run-1"))
    assert raised.value.key == "run-1:call-1"


@sync
async def test_the_key_is_the_ledgers_and_the_call_is_not_sent_again():
    context = ctx(run_id="run-1", guarded_calls=True, side_effects=InMemorySideEffectStore())
    with LostServer(CLOSE) as server:
        for _ in range(2):
            with pytest.raises(SideEffectOutcomeUnknown) as raised:
                await call(server.url(), context=context)
            assert raised.value.key == "run-1:m0:call-1"
        assert len(server.requests) == 1


# ------------------------------------------------------------------------------- nothing was sent


@sync
async def test_a_refused_connection_is_connect_failed_and_says_not_sent(caplog):
    caplog.set_level(logging.WARNING, "eap_worker.http_tool")
    result = await call(f"http://127.0.0.1:{refusing_port()}/x", json={"a": 1})
    assert result["error"]["code"] == "http_connect_failed"
    assert any("sent=False" in r.getMessage() for r in caplog.records)


@sync
async def test_a_connect_that_does_not_finish_in_time_is_a_timeout_result():
    with LostServer(SILENT) as server:  # takes the TCP connection and never finishes the TLS handshake
        result = await call(server.url(scheme="https"), json={"a": 1})
    assert result["error"]["code"] == "http_timeout" and server.requests == []


@sync
async def test_a_tls_failure_is_connect_failed():
    with LostServer(NOT_TLS) as server:
        result = await call(server.url(scheme="https"), json={"a": 1})
    assert result["error"]["code"] == "http_connect_failed" and server.requests == []


@sync
async def test_a_body_source_that_times_out_sends_nothing():
    with LostServer(answer(200), source=SILENT) as server:
        result = await call(server.url(), body_from_url={"url": server.url("source"), "allowed_hosts": ["127.0.0.1"]})
    assert result["error"]["code"] == "body_source_rejected" and server.requests == [("GET", "/source")]


# ------------------------------------------------------------------------------- redirects

FOLLOW = {"max_redirects": 2, "redirect_allowed_hosts": ["127.0.0.1"]}


@sync
async def test_a_hop_that_cannot_connect_after_a_sent_post_raises():
    with LostServer(answer(307, location=f"http://127.0.0.1:{refusing_port()}/y")) as server:
        with pytest.raises(SideEffectOutcomeUnknown):
            await call(server.url(), json={"a": 1}, **FOLLOW)
        assert server.requests == [("POST", "/x")]


@sync
async def test_a_303_whose_get_hangs_raises():
    with LostServer(answer(303, location="/y"), y=SILENT) as server:
        server_url = server.url("start")
        with pytest.raises(SideEffectOutcomeUnknown):
            await call(server_url, json={"a": 1}, **FOLLOW)
        assert server.requests == [("POST", "/start"), ("GET", "/y")]


@sync
async def test_a_redirected_get_that_hangs_is_an_error_object():
    with LostServer(answer(302, location="/y"), y=SILENT) as server:
        result = await call(server.url("start"), "GET", **FOLLOW)
    assert result["error"]["code"] == "http_timeout" and len(result["redirected_from"]) == 2


@sync
async def test_a_redirect_that_is_refused_stays_a_result():
    with LostServer(answer(307, location="http://elsewhere.example/y")) as server:
        result = await call(server.url(), json={"a": 1}, max_redirects=1)
    assert result["status"] == 307 and result["error"]["code"] == "host_not_allowed"


# ------------------------------------------------------------------------------- an answer arrived


@sync
async def test_an_error_status_is_still_a_result():
    with LostServer(answer(502, b"bad gateway")) as server:
        result = await call(server.url(), json={"a": 1})
    assert result["status"] == 502 and result["ok"] is False


@pytest.mark.parametrize("reducer", [{}, {"response_query": {"expression": "a"}}])
@sync
async def test_response_too_large_says_the_request_was_answered(reducer):
    with LostServer(answer(201, b'{"a": "' + b"x" * 500 + b'"}', Content_Type="application/json")) as server:
        result = await call(server.url(), max_response_bytes=10, **reducer)
    assert result["error"] == {"code": "response_too_large",
                               "message": "the response body is larger than max_response_bytes"}
    assert result["request"] == {"status": 201}


# ------------------------------------------------------------------------------- answered, or refused by the client


class _CloseFails:
    """The real client; closing it fails after it has done its work."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def __aenter__(self) -> Any:
        return await self.inner.__aenter__()

    async def __aexit__(self, *exc: Any) -> None:
        await self.inner.__aexit__(*exc)
        if exc[0] is None:
            raise httpx2.ReadError("closing the connection failed")


@pytest.mark.parametrize("method", ["POST", "GET"])
@sync
async def test_an_answer_that_was_read_is_kept_when_closing_fails(method, monkeypatch):
    real = http_tool.new_client
    monkeypatch.setattr(http_tool, "new_client", lambda *args: _CloseFails(real(*args)))
    with LostServer(answer(201, b"made")) as server:
        result = await call(server.url(), method)
        assert (result["status"], result["text"]) == (201, "made")
        assert server.requests == [(method, "/x")]


@pytest.mark.parametrize("headers", [{"X-A": "a\nb"}, {"Bad Name": "v"}])
@sync
async def test_headers_the_client_refuses_to_write_are_an_ordinary_error(headers):
    with LostServer(CLOSE) as server:
        result = await call(server.url(), headers=headers, json={"a": 1})
        assert result["error"]["code"] == "http_connect_failed"
        assert server.requests == []


@sync
async def test_a_hop_sent_before_a_refused_one_still_counts():
    """No redirect can make the client refuse headers it has just written, so the hooks are called as it would."""
    outgoing = http_tool._Outgoing("POST", None, None, None, None)
    refused = {"exception": httpcore2.LocalProtocolError("refused")}
    await outgoing.trace("http11.send_request_headers.started", {})
    await outgoing.trace("http11.send_request_headers.started", {})
    await outgoing.trace("http11.send_request_headers.failed", refused)
    assert outgoing.sent == {"POST"}
