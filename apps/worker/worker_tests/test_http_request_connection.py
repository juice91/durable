"""`http.request` through a connection (eap_worker.connection_calls): where the credential comes from, where it may
go, and what a refusal says. No network and no database: a mock transport answers, a dict stands in for the
connections and another for the secret store. All values are obviously fake."""

from __future__ import annotations

import asyncio
import base64
import functools
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from eap_run_store.kb_sources import Connection
from eap_schemas.http_request import http_request_summary
from eap_schemas.tools import TOOL_DECLARATIONS, HttpRequestInput, HttpRequestUnsafeInput
from eap_secrets import SecretsError
from eap_worker import connection_calls, guarded_call, http_tool
from eap_worker.grants import Denial
from eap_worker.guarded_call import guarded_agent_call
from eap_worker.http_tool import http_request

TOKEN = "FAKE-crm-token-4d9e1b7c"
PASSWORD = "FAKE-crm-password-92ab"
SECRETS = {"crm_token": TOKEN, "crm_password": PASSWORD}
BASIC = base64.b64encode(f"svc:{PASSWORD}".encode()).decode()
POLICY = guarded_call.ToolPolicy(secrets=TOOL_DECLARATIONS["http.request"].secret_args)


def row(name: str = "crm", **changes: Any) -> Connection:
    return replace(
        Connection(
            id=f"id-{name}", tenant_id="t1", name=name, kind="api_token", base_url="https://api.example.com/v2",
            config={}, credential_refs={"token": "secret:crm_token"}, enabled=True, last_checked_at=None,
            last_status=None, last_error_code=None, created_at=None, updated_at=None, service="custom",
        ),
        **changes,
    )


def sync(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return run


class Wire:
    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.answer: Any = lambda request: httpx2.Response(200, json={"ok": True})

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        answer = self.answer(request)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Rows:
    """The stores' stand-in: rows by (tenant, name), and what was noted as used."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], Connection] = {}
        self.touched: list[str] = []
        self.read: list[str] = []  # secret names read, in order

    def add(self, connection: Connection) -> None:
        self.rows[(connection.tenant_id, connection.name)] = connection

    def get_by_name(self, tenant_id: str, name: str) -> Connection | None:
        return self.rows.get((tenant_id, name))

    def touch_used(self, tenant_id: str, connection_id: str) -> None:
        self.touched.append(connection_id)


@pytest.fixture
def wire(monkeypatch) -> Wire:
    wire = Wire()
    monkeypatch.setattr(
        http_tool, "new_client",
        lambda policy, timeout_s: httpx2.AsyncClient(transport=httpx2.MockTransport(wire.handler)),
    )
    return wire


@pytest.fixture
def rows(monkeypatch) -> Rows:
    rows = Rows()
    rows.add(row())
    monkeypatch.setattr(connection_calls, "ConnectionStore", lambda engine: rows)
    monkeypatch.setattr(connection_calls, "connection_engine", lambda: None)

    def lookup(name: str) -> str | None:
        rows.read.append(name)
        return SECRETS.get(name)

    monkeypatch.setattr(guarded_call, "secret_lookup", lambda engine, tenant_id: lookup)
    return rows


def context(**deps: Any) -> Any:
    return SimpleNamespace(deps=SimpleNamespace(tenant_id="t1", run_id=None, **deps), tool_call_id="c1")


async def call(ctx: Any = None, **kw: Any) -> dict[str, Any]:
    """`http_request` through the guarded call, as every caller reaches it (no ledger here)."""
    ctx = ctx or context()
    args = {"method": "GET", "connection": "crm", "path": "/contacts", **kw}
    args = {k: v for k, v in args.items() if v is not None}
    return await guarded_agent_call(ctx, POLICY, args, lambda a: http_request(ctx, **a))


def code(result: dict[str, Any]) -> str:
    return result["error"]["code"]


def shown(result: Any) -> str:
    return json.dumps(result)


# ------------------------------------------------------------------------------- the credential


@sync
async def test_the_credential_is_added_and_the_result_is_masked(wire, rows):
    wire.answer = lambda r: httpx2.Response(
        200, json={"auth": r.headers["authorization"]}, headers={"x-request-id": r.headers["authorization"]})
    result = await call()
    (request,) = wire.requests
    assert str(request.url) == "https://api.example.com/v2/contacts"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert result["json"] == {"auth": "Bearer [REDACTED]"}
    assert TOKEN not in shown(result)
    assert rows.touched == ["id-crm"]


@sync
async def test_a_full_url_on_an_allowed_host_is_accepted(wire, rows):
    result = await call(path=None, url="https://api.example.com/next?page=2")
    assert result["status"] == 200
    assert str(wire.requests[0].url) == "https://api.example.com/next?page=2"
    assert wire.requests[0].headers["authorization"] == f"Bearer {TOKEN}"


@sync
async def test_basic_masks_the_encoded_pair_too(wire, rows):
    rows.add(row(kind="basic", config={"auth": {"username": "svc"}}, credential_refs={"password": "secret:crm_password"}))
    wire.answer = lambda r: httpx2.Response(200, text=f"{r.headers['authorization']} {PASSWORD} {BASIC}")
    result = await call()
    assert wire.requests[0].headers["authorization"] == f"Basic {BASIC}"
    assert PASSWORD not in shown(result) and BASIC not in shown(result)


@sync
async def test_a_query_credential_keeps_the_urls_own_query(wire, rows):
    rows.add(row(config={"auth": {"in": "query", "name": "api_key"}}))
    wire.answer = lambda r: httpx2.Response(200, text=str(r.url))
    result = await call(path="/a?b=1&b=2")
    assert wire.requests[0].url.params.multi_items() == [("b", "1"), ("b", "2"), ("api_key", TOKEN)]
    assert "authorization" not in wire.requests[0].headers
    assert TOKEN not in shown(result)


@sync
async def test_a_query_credential_and_a_query_argument(wire, rows):
    rows.add(row(config={"auth": {"in": "query", "name": "api_key"}}))
    await call(query={"limit": "5"})
    assert wire.requests[0].url.params.multi_items() == [("limit", "5"), ("api_key", TOKEN)]


@sync
async def test_a_pasted_newline_is_trimmed_and_masked(wire, rows, monkeypatch):
    monkeypatch.setitem(SECRETS, "crm_token", TOKEN + "\r\n")
    wire.answer = lambda r: httpx2.Response(200, text=r.headers["authorization"])
    result = await call()
    assert wire.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in shown(result)


@sync
async def test_an_optional_token_may_be_absent(wire, rows):
    rows.add(row(name="gh", service="github", base_url=None, credential_refs={}))
    result = await call(connection="gh", path="/rate_limit")
    assert result["status"] == 200 and "authorization" not in wire.requests[0].headers


@sync
async def test_a_client_error_that_quotes_the_credential_reaches_nothing(wire, rows, caplog):
    wire.answer = lambda r: httpx2.ConnectError(f"could not send Bearer {TOKEN} to {r.url}")
    result = await call()
    assert code(result) == "http_connect_failed"
    assert TOKEN not in shown(result) and TOKEN not in caplog.text


# ------------------------------------------------------------------------------- refusals


def _refusal_cases(rows: Rows, monkeypatch, wanted: str) -> dict[str, Any]:
    """The arguments (and the state) that give refusal `wanted`."""
    if wanted == "connection_not_found":
        return {"connection": "nope"}
    if wanted == "connection_disabled":
        rows.add(row(enabled=False))
    if wanted == "connection_not_granted":
        monkeypatch.setattr(
            connection_calls, "denial_for_connection",
            lambda *a: Denial("connection", "crm", "not_granted", "agent P is not authorized to use connection crm"))
        monkeypatch.setattr(connection_calls, "record_denial", lambda *a: None)
    if wanted == "connection_host_refused":
        return {"path": None, "url": "https://evil.example.org/x"}
    if wanted == "connection_mode_unsupported":
        rows.add(row(kind="oauth2_client_credentials"))
    if wanted == "auth_conflict":
        return {"headers": {"authorization": "x"}}
    if wanted == "secret_not_found":
        rows.add(row(credential_refs={"token": "secret:gone"}))
    if wanted == "connection_target_invalid":
        return {"path": "//evil.example.org/x"}
    return {}


@pytest.mark.parametrize("wanted", [
    "connection_not_found", "connection_disabled", "connection_not_granted", "connection_host_refused",
    "connection_mode_unsupported", "auth_conflict", "secret_not_found", "connection_target_invalid",
])
def test_a_refusal_sends_nothing(wire, rows, monkeypatch, wanted):
    result = asyncio.run(call(**_refusal_cases(rows, monkeypatch, wanted)))
    assert set(result) == {"error"} and code(result) == wanted
    message = result["error"]["message"]
    for leaked in (TOKEN, "example.com", "example.org", "/contacts", "/x"):
        assert leaked not in message
    assert wire.requests == [] and rows.touched == []


@pytest.mark.parametrize("wanted", [
    "connection_not_found", "connection_disabled", "connection_not_granted", "connection_host_refused",
    "connection_mode_unsupported",
])
def test_no_secret_is_read_before_the_host_is_accepted(wire, rows, monkeypatch, wanted):
    asyncio.run(call(**_refusal_cases(rows, monkeypatch, wanted)))
    assert rows.read == []


@sync
async def test_an_unreadable_secret_sends_nothing(wire, rows, monkeypatch):
    def broken(engine: Any, tenant_id: str) -> Any:
        def lookup(name: str) -> str:
            raise SecretsError("cannot decrypt")

        return lookup

    monkeypatch.setattr(guarded_call, "secret_lookup", broken)
    assert code(await call()) == "secret_unreadable"
    assert wire.requests == []


@pytest.mark.parametrize(("kw", "place"), [
    ({"path": "/a?api_key=x"}, "query"),
    ({"path": "/a?API%5Fkey=x"}, "query"),
    ({"path": "/a?b=1;api_key=x"}, "query"),
    ({"path": None, "url": "https://api.example.com/a?api_key=x"}, "query"),
    ({"query": {"api_key": "x"}}, "query"),
    ({"headers": {"X-API-Key": "x"}}, "header"),
])
def test_a_step_may_not_set_what_the_mode_writes(wire, rows, kw, place):
    auth = {"in": "query", "name": "api_key"} if place == "query" else {"name": "x-api-key"}
    rows.add(row(config={"auth": auth}))
    assert code(asyncio.run(call(**kw))) == "auth_conflict"
    assert wire.requests == []


@pytest.mark.parametrize("kw", [
    {"connection": None, "path": None},
    {"connection": None, "path": "/a"},
    {"connection": None, "path": "/a", "url": "https://api.example.com/x"},
    {"path": None},
    {"url": "https://api.example.com/x"},  # beside the default path
])
def test_what_to_call_is_missing_or_contradictory(wire, rows, kw):
    assert code(asyncio.run(call(**kw))) == "connection_target_invalid"
    assert wire.requests == [] and rows.read == []


@sync
async def test_an_agent_that_does_not_list_it_is_refused(wire, rows):
    ctx = context(spec=SimpleNamespace(connections=("billing",)))
    assert code(await call(ctx)) == "connection_not_granted"
    assert wire.requests == [] and rows.read == []
    listed = context(spec=SimpleNamespace(connections=("crm",)))
    assert (await call(listed))["status"] == 200


# ------------------------------------------------------------------------------- redirects


def redirecting(*hops: str):
    """An answer that redirects along `hops` and then answers 200."""
    remaining = list(hops)
    return lambda r: (
        httpx2.Response(302, headers={"location": remaining.pop(0)}) if remaining else httpx2.Response(200, json={}))


@pytest.fixture
def resolves(monkeypatch):
    async def resolve_checked(self, host, port):
        return []

    monkeypatch.setattr("eap_secrets.outbound.OutboundPolicy.resolve_checked", resolve_checked)


@sync
async def test_a_redirect_to_an_allowed_host_keeps_the_credential(wire, rows, resolves):
    rows.add(row(config={"allowed_hosts": ["api.example.com", "files.example.com"]}))
    wire.answer = redirecting("https://files.example.com/f")
    result = await call(max_redirects=2)  # no `redirect_allowed_hosts`: the connection allows the host
    assert result["status"] == 200
    assert [r.headers.get("authorization") for r in wire.requests] == [f"Bearer {TOKEN}"] * 2


@sync
async def test_a_redirect_to_another_host_drops_it_for_good(wire, rows, resolves):
    wire.answer = redirecting("https://cdn.example.org/a", "https://api.example.com/back")
    result = await call(max_redirects=3, redirect_allowed_hosts=["cdn.example.org"])
    assert result["status"] == 200
    assert [r.url.host for r in wire.requests] == ["api.example.com", "cdn.example.org", "api.example.com"]
    assert [r.headers.get("authorization") for r in wire.requests] == [f"Bearer {TOKEN}", None, None]


@sync
async def test_a_query_credential_is_dropped_for_good_too(wire, rows, resolves):
    rows.add(row(config={"auth": {"in": "query", "name": "api_key"}}))
    wire.answer = redirecting("https://cdn.example.org/a", "https://api.example.com/back?page=2")
    await call(max_redirects=3, redirect_allowed_hosts=["cdn.example.org"], query={"limit": "1"})
    assert [r.url.params.get("api_key") for r in wire.requests] == [TOKEN, None, None]


@sync
async def test_a_query_credential_follows_to_an_allowed_host_once(wire, rows, resolves):
    rows.add(row(config={"auth": {"in": "query", "name": "api_key"},
                         "allowed_hosts": ["api.example.com", "files.example.com"]}))
    # A service that repeats the query, the key included, in its location.
    wire.answer = redirecting(f"https://files.example.com/f?page=2&api_key={TOKEN}", "/g")
    result = await call(max_redirects=3)
    assert result["status"] == 200
    assert [r.url.params.multi_items() for r in wire.requests][1:] == [
        [("page", "2"), ("api_key", TOKEN)], [("api_key", TOKEN)]]
    assert TOKEN not in shown(result)


@sync
async def test_a_location_holding_the_key_is_not_followed_to_another_host(wire, rows, resolves):
    wire.answer = redirecting(f"https://cdn.example.org/a?t={TOKEN}")
    result = await call(max_redirects=1, redirect_allowed_hosts=["cdn.example.org"])
    assert code(result) == "redirect_refused" and len(wire.requests) == 1
    assert TOKEN not in shown(result)


@sync
async def test_a_redirect_to_an_unlisted_host_is_refused(wire, rows, resolves):
    wire.answer = redirecting("https://cdn.example.org/a")
    assert code(await call(max_redirects=1)) == "redirect_refused"
    assert len(wire.requests) == 1


@sync
async def test_a_body_source_is_fetched_without_the_credential(wire, rows, resolves):
    wire.answer = lambda r: (
        httpx2.Response(200, content=b"img", headers={"content-type": "image/png"})
        if r.url.host == "img.example.org" else httpx2.Response(200, json={}))
    await call(method="POST", body_from_url={"url": "https://img.example.org/a.png",
                                              "allowed_hosts": ["img.example.org"]})
    source, sent = wire.requests
    assert "authorization" not in source.headers and sent.headers["authorization"] == f"Bearer {TOKEN}"


# ------------------------------------------------------------------------------- the arguments and the card


def test_without_a_connection_nothing_changed():
    plain = HttpRequestInput.model_validate({"method": "GET", "url": "https://api.example.com/x"})
    assert "connection" not in plain.model_dump(mode="json") and "path" not in plain.model_dump(mode="json")
    through = HttpRequestInput.model_validate({"method": "GET", "connection": "crm", "path": "/x"})
    dumped = through.model_dump(mode="json")
    assert dumped["connection"] == "crm" and dumped["path"] == "/x" and "url" not in dumped
    assert TOOL_DECLARATIONS["http.request"].input_json_schema()["required"] == ["method"]


def test_the_unsafe_tool_has_no_connection_argument():
    schema = TOOL_DECLARATIONS["http.request_unsafe"].input_json_schema()
    assert schema["required"] == ["method", "url"]
    assert not {"connection", "path"} & set(schema["properties"])
    with pytest.raises(ValueError):
        HttpRequestUnsafeInput.model_validate({"method": "GET", "url": "http://a.test/", "connection": "crm"})
    from eap_runtime import ToolRegistry

    registry = ToolRegistry()
    http_tool.register_http_tool(registry)  # raises when a signature and its declaration differ


def test_the_card_names_the_connection():
    assert http_request_summary({"method": "post", "connection": "crm", "path": "/crm/v3/objects?x=1"}) \
        == "POST /crm/v3/objects through connection crm"
    assert http_request_summary({"method": "GET", "connection": "crm", "url": "https://api.example.com/a?k=1"}) \
        == "GET api.example.com/a through connection crm"
    assert http_request_summary(
        {"method": "GET", "connection": "crm", "path": "/a", "headers": {"X-Other": "secret:other"}}
    ) == "GET /a through connection crm using secret other"
