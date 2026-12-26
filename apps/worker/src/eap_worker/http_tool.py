"""`http.request`: one HTTPS request from a run or a workflow step.

The platform's general HTTP tool: a workflow can call a JSON API with a credential, an agent can too
(behind an approval when it names a secret).

- Arguments: `eap_schemas.tools.HttpRequestInput`. The tool itself answers the stable codes
  `url_not_https` and `body_conflict` (a result, so an agent run and a workflow step see the same).
- Secrets: a string equal to `secret:<name>` in headers, query, json or body, or containing one (headers
  only: `Bearer secret:<name>`), is replaced by the tenant's stored value by the guarded call every tool goes
  through (eap_worker.guarded_call, from this tool's declaration), right before this tool runs. The recorded
  arguments, events, spans and the step output keep the reference only. The response (headers, json, text) is
  redacted here with `secret_variants` of the values used, on every exit and after any redirect, as are the
  `location` header and `redirected_from`. An unknown reference is the result `secret_not_found`
  and nothing is sent.
- Connections (`connection`, a name from Settings → Connections, with `path` or `url`): eap_worker.connection_calls
  checks the agent's list, the connection, the run's grant and the address before it reads a secret, and the auth
  mode's header or query parameter is added here. A redirect to a host the connection allows keeps it; a redirect to
  any other host drops it for good. A call without `connection` or `url`, with `path` alone, or with both `path` and
  `url` is `connection_target_invalid`. No approval card by default.
- Outbound: the tenant `OutboundPolicy` through its `GuardedTransport` (https only, public addresses only,
  checked again at connect, redirects are followed when `max_redirects > 0`; each hop is checked like a new
  request and must stay on the same host or an allowed one).
- Result: `{status, ok, headers, json | text, truncated?, elapsed_ms, redirected_from?}`. A non-2xx status is
  a result. A transport failure is `{error: {code, message}}` with `outbound_blocked`, `http_timeout`,
  `http_connect_failed`, `secret_not_found`, `secret_unreadable`, `response_too_large` (with
  `request: {status}`). The messages are fixed texts: never the URL, a header or an exception text.
- A lost answer: for a call on the ledger (every method but GET) an error object means that nothing was sent. When
  the request may have been sent and no complete answer arrived (`timeout_s`, a read or write error, a closed
  connection, a protocol error, also while the body is read), and after any failure that follows a sent non-GET hop
  of a redirect chain, the tool raises `SideEffectOutcomeUnknown`: the run ends `needs_attention`. "Sent" is what
  httpx2's `trace` extension reports, not a guess from the exception (headers the client refuses to write were not
  sent). A failure to close after the complete answer was read keeps the answer. An answer such as 502 or 504 from a proxy is
  a result like any other, and does not prove that the service behind it did nothing.
- `max_redirects`: integer 0 to 5, default 0. When > 0, redirects (301/302/303/307/308) are followed up to the
  limit. Each hop is checked like a new request and must stay on the same host and port as the original URL or go
  to a host in `redirect_allowed_hosts` (host names, at most 20; no other `allowed_hosts` applies to redirects).
  Another port counts as another host. Cookies a server set are not carried to another host. A cross-host hop drops the `Authorization` and `Cookie` headers and every header,
  query parameter and body that holds a secret value, for that hop and all later ones; a location that holds one
  is not followed to another host (`redirect_refused`). 303 and 301/302 on POST switch to GET without a body;
  307/308 otherwise keep the method and body (a `body_from_url` body included). The result gains `redirected_from`
  (the chain of URLs) only when at least one hop was followed.
- `body_from_url` (`HttpBodySource`: `url`, `max_bytes` default 1,000,000 and at most 5,000,000, `allowed_hosts`): the
  request body is fetched first, by a GET through the same guarded client (https only, public addresses only,
  redirects not followed: a 3xx is refused), from a host in `allowed_hosts` only, and must answer `image/*`; at
  most `max_bytes` are read (a longer body, or a larger content-length, is refused). Those bytes are the request
  body, with `Content-Type` set to the fetched one unless the caller set one. Any refusal is
  `{error: {code: "body_source_rejected", detail}}` with a fixed detail (never the URL), and nothing is sent.
  It excludes `json` and `body` (`body_conflict`). The main request's result is unchanged.
- Reducers (`response_query`, `extract_html`, `parse_feed`; at most one, else `reducer_conflict`): a workflow step's
  output is capped at 32 KiB, so one reducer shrinks the body in this tool and only its result is recorded (the raw
  body never is). With a reducer `max_response_bytes` may go up to 1 MiB (256 KiB without one:
  `max_response_bytes_too_large`). `response_query` is `json.query` over the JSON body (the result is `json`);
  `extract_html` is `html.extract` over the text (the extraction is `text`; `base_url` defaults to the request
  url); `parse_feed` is `feed.parse` over the text (the parsed result is `text`). The result keeps `status`, `ok`,
  `headers`, `elapsed_ms` and adds `reduced: {kind, input_bytes}`. A reducer failure is that tool's own
  `{error: {code, message}}` with `request: {status}` alongside (`response_not_json` when `response_query` met a
  body that is not JSON). A non-2xx status applies the reducer when the body allows it; otherwise the normal
  result with `text` cut to 4 KiB. `drop_response_paths` applies before `response_query`.
- Gating: an agent run's call that names a secret waits for an approval (`SpecCapability`,
  eap_worker.capabilities); a workflow tool step does not (the spec was published by a person).
- Repeats: a request other than GET goes on the side-effect ledger, in an agent run as in a workflow step: it
  is not sent again after a crash or a lost answer (`needs_attention`).
- Architect notes: article pages often answer 301 to a canonical URL (trailing slash, www); set `max_redirects: 3`
  on page fetches to follow these redirects safely, with each hop checked like a new request and constrained to
  the same host or hosts listed in `redirect_allowed_hosts`.

`http.request_unsafe` is the same tool with another reach, for internal services an operator listed in
EAP_HTTP_UNSAFE_ALLOW_HOSTS (`OutboundPolicy.for_listed_hosts`): http or https, private addresses included, and nothing
else. Its URL, the `body_from_url` URL and every redirect hop must be on the list, else `host_not_allowed`; a redirect
still needs the call's `redirect_allowed_hosts` to change host, and a hop from https down to http counts as one. Over
http a secret the call names travels in plaintext: that is what the operator's list accepts. It does not read
EAP_MCP_DEV_ALLOW_HOSTS, and with an empty list it reaches nothing (and is offered nowhere). An agent's call of it
always waits for a person (eap_worker.capabilities); a workflow step using it is warned about at publish.
"""

from __future__ import annotations

import asyncio
import inspect
import json as jsonlib
import logging
import time
from urllib.parse import unquote, unquote_plus, urlencode, urljoin, urlsplit, urlunsplit
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpcore2
import httpx2
from pydantic import Field
from pydantic_ai import RunContext
from pydantic_core import to_jsonable_python

from eap_connections import host_allowed
from eap_runtime import RunDeps, SideEffectOutcomeUnknown, ToolRegistry
from eap_schemas.http_request import http_request_summary
from eap_schemas.tools import unsafe_http_hosts
from eap_schemas.tools import (
    HTTP_MAX_REDUCED_RESPONSE_BYTES_CAP,
    HTTP_MAX_RESPONSE_BYTES_CAP,
    TOOL_DECLARATIONS,
    UNSAFE_HTTP_HOSTS_ENV,
    FeedInput,
    HttpBodySource,
    HttpExtractHtml,
    HttpParseFeed,
    HttpResponseQuery,
)
from eap_secrets.outbound import OutboundBlocked, OutboundPolicy
from eap_secrets.outbound_errors import walk_chain
from eap_secrets.redaction import cut_redacted, mask_split_secrets, redact, secret_variants
from eap_worker import connection_calls
from typing import Annotated, Literal

from eap_worker.feed_tool import feed_parse
from eap_worker.html_extract_tool import html_extract
from eap_worker.json_query_tool import json_query
from eap_worker.guarded_call import ToolPolicy, secret_values

log = logging.getLogger("eap_worker.http_tool")

TOOL_ID = "http.request"
UNSAFE_TOOL_ID = "http.request_unsafe"
RESPONSE_HEADERS = ("content-type", "content-length", "location", "retry-after", "x-request-id")
RESPONSE_HEADER_PREFIXES = ("ratelimit-",)
MAX_HEADER_VALUE_CHARS = 512
NON_2XX_TEXT_BYTES = 4096


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


# ------------------------------------------------------------------------------------- seams


def outbound_policy() -> OutboundPolicy:
    """The tenant outbound policy (private, link-local and metadata addresses blocked). A seam for tests."""
    return OutboundPolicy.from_env()


def unsafe_outbound_policy() -> OutboundPolicy:
    """The reach of `http.request_unsafe`: the operator's listed hosts and nothing else. A seam for tests."""
    return OutboundPolicy.for_listed_hosts(unsafe_http_hosts())


def new_client(policy: OutboundPolicy, timeout_s: float) -> httpx2.AsyncClient:
    """The guarded client: redirects are not followed, the proxy environment is ignored. A seam for tests
    (a mock transport)."""
    client = policy.http_client(timeout=httpx2.Timeout(timeout_s))
    client.headers["Accept-Encoding"] = "identity"  # raw bytes are the decoded bytes: the cap is exact
    return client


# ------------------------------------------------------------------------------------- reach

_NOT_LISTED = f"the url's host is not listed in {UNSAFE_HTTP_HOSTS_ENV}"


@dataclass(frozen=True)
class _Reach:
    """What differs between the two tools: the outbound policy, and which URLs each refuses before sending. Each
    check answers None, or the (code, message) of the refusal."""

    policy: Callable[[], OutboundPolicy]
    url: Callable[[str], tuple[str, str] | None]
    source: Callable[[str], tuple[str, str] | None]  # `body_from_url.url`
    hop: Callable[[str, OutboundPolicy], tuple[str, str] | None]  # a redirect target


def _strict_url(url: str) -> tuple[str, str] | None:
    return None if url.lower().startswith("https://") else ("url_not_https", "the url must start with https://")


def _strict_source(url: str) -> tuple[str, str] | None:
    return None if urlsplit(url).scheme == "https" else (
        "body_source_rejected", "the body source url must start with https://")


def _strict_hop(url: str, policy: OutboundPolicy) -> tuple[str, str] | None:
    return None if urlsplit(url).scheme == "https" else ("redirect_refused", "redirects must be to https only")


def _listed(url: str, policy: OutboundPolicy) -> tuple[str, str] | None:
    try:
        policy.check_url(url)
    except OutboundBlocked as exc:
        if exc.code == "url_host_not_allowed":
            return "host_not_allowed", _NOT_LISTED
        return "outbound_blocked", "the request was refused by the outbound policy"
    return None


_STRICT = _Reach(policy=lambda: outbound_policy(), url=_strict_url, source=_strict_source, hop=_strict_hop)
_UNSAFE = _Reach(
    policy=lambda: unsafe_outbound_policy(),
    url=lambda url: _listed(url, unsafe_outbound_policy()),
    source=lambda url: _listed(url, unsafe_outbound_policy()),
    hop=_listed,
)


# ------------------------------------------------------------------------------------- response


def _failure_code(exc: BaseException) -> str:
    chain = list(walk_chain(exc))
    if any(isinstance(e, OutboundBlocked) for e in chain):
        return "outbound_blocked"
    if any(isinstance(e, (TimeoutError, httpx2.TimeoutException)) for e in chain):
        return "http_timeout"
    return "http_connect_failed"


_FAILURES = {
    "outbound_blocked": "the request was refused by the outbound policy",
    "http_timeout": "the request timed out",
    "http_connect_failed": "the connection could not be made",
}


def _writes(method: str) -> bool:
    """Whether a request with this method goes on the side-effect ledger (the declaration's `repeatable_when`)."""
    repeatable_when = TOOL_DECLARATIONS[TOOL_ID].repeatable_when
    return ToolPolicy(side_effect=True, repeatable_when=repeatable_when).needs_ledger({"method": method})


def _redact_url(url: str, variants: list[str]) -> str:
    """`url` redacted; also when a value only shows once the URL is percent- or form-decoded."""
    red = redact(url, variants)
    for decoded in (unquote(red), unquote_plus(red)):
        clean = redact(decoded, variants)
        if clean != decoded:
            return clean
    return red


def _header_value(name: str, value: str, variants: list[str]) -> str:
    """Redacted first, cut second: a cut value could keep a part that no longer matches."""
    clean = _redact_url(value, variants) if name == "location" else redact(value, variants)
    return clean[:MAX_HEADER_VALUE_CHARS]


def _kept_headers(headers: httpx2.Headers, variants: list[str]) -> dict[str, str]:
    kept: dict[str, str] = {}
    for name, value in headers.items():
        lowered = name.lower()
        if lowered in RESPONSE_HEADERS or lowered.startswith(RESPONSE_HEADER_PREFIXES):
            kept[lowered] = _header_value(lowered, value, variants)
    return kept


async def _read(response: httpx2.Response, limit: int) -> tuple[bytes, bool]:
    """At most `limit` body bytes, and whether the body had more."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        chunks.append(chunk)
        if total > limit:
            return b"".join(chunks)[:limit], True
    return b"".join(chunks), False


def _is_json(content_type: str) -> bool:
    media = content_type.split(";", 1)[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


def _text_window(raw: bytes, cap: int, more: bool, variants: list[str]) -> tuple[str, bool]:
    """The redacted text of `raw` cut to `cap` bytes, with nothing that could be part of a secret straddling a
    cut (`cut_redacted`; `more`: the body goes on after `raw`)."""
    # One character past the cap, so an overflow still shows in the byte length below.
    red = cut_redacted(raw.decode("utf-8", errors="replace"), variants, cap + 1, more=more)
    truncated = more or len(raw) > cap
    cut = red.encode("utf-8")
    if len(cut) > cap:
        cut = cut[:cap]
        truncated = True
    return cut.decode("utf-8", errors="ignore"), truncated


def drop_paths(value: Any, pointers: Sequence[str]) -> Any:
    """`value` without the members the JSON pointers (RFC 6901) name; a path that does not exist, or a value
    that is not an object or array, is left alone."""
    if not isinstance(value, (dict, list)):
        return value
    for pointer in pointers:
        tokens = [t.replace("~1", "/").replace("~0", "~") for t in pointer.split("/")[1:]]
        parent: Any = value
        for token in tokens[:-1]:
            if isinstance(parent, dict):
                parent = parent.get(token)
            elif isinstance(parent, list) and token.isdigit() and int(token) < len(parent):
                parent = parent[int(token)]
            else:
                parent = None
                break
        last = tokens[-1] if tokens else None
        if last is None:
            continue
        if isinstance(parent, dict):
            parent.pop(last, None)
        elif isinstance(parent, list) and last.isdigit() and int(last) < len(parent):
            del parent[int(last)]
    return value


Reducer = tuple[str, Callable[[Any], dict[str, Any]]]


def _reduce(kind: str, reduce: Callable[[Any], dict[str, Any]], raw: bytes, variants: list[str],
            drop: Sequence[str]) -> dict[str, Any]:
    """`{value}` or the reducer's own `{error}`."""
    if kind == "response_query":
        try:
            parsed = jsonlib.loads(raw.decode("utf-8"))
        except ValueError:
            return _error("response_not_json", "the response body is not JSON")
        outcome = reduce(redact(mask_split_secrets(drop_paths(parsed, drop), variants), variants))
        if "error" in outcome:
            return outcome
        return {"value": redact(mask_split_secrets(outcome["result"], variants), variants)}
    outcome = reduce(redact(raw.decode("utf-8", errors="replace"), variants))
    if "error" in outcome:
        return outcome
    return {"value": redact(mask_split_secrets(outcome, variants), variants)}


def _too_large(response: httpx2.Response) -> dict[str, Any]:
    """With the status, so that a caller can tell the request arrived."""
    return {**_error("response_too_large", "the response body is larger than max_response_bytes"),
            "request": {"status": response.status_code}}


async def _answer(
    response: httpx2.Response, max_bytes: int, variants: list[str], started: float, drop: Sequence[str] = (),
    reducer: Reducer | None = None,
) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    width = (max(len(v) for v in variants) + 4) * 4 if variants else 0
    declared = response.headers.get("content-length")
    is_json = _is_json(content_type)
    ok = 200 <= response.status_code < 300
    if reducer is not None:
        if ok and declared and declared.isdigit() and int(declared) > max_bytes:
            return _too_large(response)
        raw, more = await _read(response, max_bytes)
        if ok and more:
            return _too_large(response)
        if not more:
            kind, reduce = reducer
            outcome = _reduce(kind, reduce, raw, variants, drop)
            if "error" not in outcome:
                reduced: dict[str, Any] = {
                    "status": response.status_code,
                    "ok": ok,
                    "headers": _kept_headers(response.headers, variants),
                    "reduced": {"kind": kind, "input_bytes": len(raw)},
                    "json" if kind == "response_query" else "text": outcome["value"],
                }
                reduced["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                return reduced
            if ok:
                return {**outcome, "request": {"status": response.status_code}}
        # a non-2xx answer the reducer cannot read: the normal result, the body cut to 4 KiB
        text, truncated = _text_window(raw, NON_2XX_TEXT_BYTES, more, variants)
        result = {"status": response.status_code, "ok": ok, "headers": _kept_headers(response.headers, variants), "text": text}
        if truncated:
            result["truncated"] = True
        result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return result
    if is_json and declared and declared.isdigit() and int(declared) > max_bytes:
        return _too_large(response)
    raw, more = await _read(response, max_bytes + width + 1 if not is_json else max_bytes)
    result = {
        "status": response.status_code,
        "ok": ok,
        "headers": _kept_headers(response.headers, variants),
    }
    if is_json:
        if more:
            return _too_large(response)
        try:
            parsed = jsonlib.loads(raw.decode("utf-8"))
        except ValueError:
            pass  # not JSON after all: the text path below
        else:
            result["json"] = redact(mask_split_secrets(drop_paths(parsed, drop), variants), variants)
            result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            return result
    text, truncated = _text_window(raw, max_bytes, more, variants)
    result["text"] = text
    if truncated:
        result["truncated"] = True
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


# ------------------------------------------------------------------------------------- body source


def _rejected(detail: str) -> dict[str, Any]:
    return {"error": {"code": "body_source_rejected", "detail": detail}}


async def _fetch_source(reach: _Reach, source: HttpBodySource, timeout_s: int) -> tuple[bytes, str] | dict[str, Any]:
    """The bytes and content type of `source.url`, or a `body_source_rejected` result."""
    try:
        parts = urlsplit(source.url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return _rejected("the body source url is not valid")
    if not host:
        return _rejected("the body source url must start with https://")
    if refusal := reach.source(source.url):
        code, message = refusal
        return _rejected(message) if code == "body_source_rejected" else _error(code, message)
    if host not in {h.strip().lower() for h in source.allowed_hosts}:
        return _rejected("the body source host is not in allowed_hosts")
    try:
        async with new_client(reach.policy(), float(timeout_s)) as client:
            async with asyncio.timeout(timeout_s):
                async with client.stream("GET", source.url) as response:
                    if not 200 <= response.status_code < 300:
                        return _rejected(
                            "the body source redirected (redirects are not followed)"
                            if 300 <= response.status_code < 400 else f"the body source answered status {response.status_code}"
                        )
                    media = response.headers.get("content-type", "").strip()
                    if not media.lower().startswith("image/"):
                        return _rejected("the body source is not an image (content-type must start with image/)")
                    declared = response.headers.get("content-length")
                    if declared and declared.isdigit() and int(declared) > source.max_bytes:
                        return _rejected("the body source is larger than max_bytes")
                    raw, more = await _read(response, source.max_bytes)
    except Exception as exc:  # noqa: BLE001 - classified; the exception text is never returned
        code = _failure_code(exc)
        log.warning("http.request body source failed code=%s error_type=%s", code, type(exc).__name__)
        return _rejected(f"the body source could not be fetched ({_FAILURES[code]})")
    if more:
        return _rejected("the body source is larger than max_bytes")
    return raw, media


# ------------------------------------------------------------------------------------- reducers


def _reducer(ctx: RunContext[RunDeps], url: str, response_query: Any, extract_html: Any, parse_feed: Any) -> Reducer | None:
    """The one reducer the call names, as (kind, function), or None."""
    if response_query is not None:
        q = response_query if isinstance(response_query, HttpResponseQuery) else HttpResponseQuery.model_validate(response_query)
        return "response_query", lambda data: json_query(ctx, data, q.expression)
    if extract_html is not None:
        e = extract_html if isinstance(extract_html, HttpExtractHtml) else HttpExtractHtml.model_validate(extract_html)
        return "extract_html", lambda text: html_extract(
            ctx, text, e.base_url or url, e.mode, e.max_graphemes, e.root_selector, e.include_patterns,
            e.exclude_patterns, e.allowed_hosts, e.limit, e.exclude_urls, e.exclude_terms,
        )
    if parse_feed is not None:
        f = parse_feed if isinstance(parse_feed, HttpParseFeed) else HttpParseFeed.model_validate(parse_feed)

        def parse(text: str) -> dict[str, Any]:
            if f.label is None:
                return feed_parse(ctx, text=text, max_items=f.max_items, max_age_hours=f.max_age_hours,
                                  include_terms=f.include_terms, exclude_urls=f.exclude_urls, exclude_terms=f.exclude_terms)
            return feed_parse(ctx, feeds=[FeedInput(text=text, label=f.label)], max_items=f.max_items,
                              max_age_hours=f.max_age_hours, include_terms=f.include_terms,
                              exclude_urls=f.exclude_urls, exclude_terms=f.exclude_terms)

        return "parse_feed", parse
    return None


# ------------------------------------------------------------------------------------- sending and redirects

REDIRECT_STATUSES = (301, 302, 303, 307, 308)
CREDENTIAL_HEADERS = ("authorization", "cookie")


def _origin(url: str) -> tuple[str, int]:
    """The host and port of an http(s) URL: what "the same host" compares."""
    parts = urlsplit(url)
    default = 80 if parts.scheme == "http" else 443
    return (parts.hostname or "").lower(), default if parts.port is None else parts.port


def _without_params(url: str, names: Sequence[str]) -> str:
    """`url` without the query parameters of these names; the rest of its query as written."""
    if not names:
        return url
    folded = {name.casefold() for name in names}
    parts = urlsplit(url)
    kept = [p for p in parts.query.split("&") if p and unquote_plus(p.split("=", 1)[0]).casefold() not in folded]
    return urlunsplit(parts._replace(query="&".join(kept)))


def _with_params(url: str, pairs: Sequence[tuple[str, str]]) -> str:
    """`url` with its own query kept and `pairs` after it, replacing any parameter of the same name."""
    parts = urlsplit(_without_params(url, [name for name, _ in pairs]))
    added = urlencode(list(pairs))
    return urlunsplit(parts._replace(query=f"{parts.query}&{added}" if parts.query else added))


@dataclass
class _Outgoing:
    """What the next hop sends."""

    method: str
    headers: dict[str, str] | None
    query: list[tuple[str, str]] | None
    json: Any
    content: bytes | None
    # A connection's credential, kept apart from what the step wrote: it goes to `kept_hosts` only, and once a
    # redirect has left them it is gone for good.
    credential_headers: dict[str, str] = field(default_factory=dict, repr=False)
    credential_query: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    kept_hosts: frozenset[str] = frozenset()
    credential_dropped: bool = False
    sent: set[str] = field(default_factory=set)  # the methods of the hops that may have reached the server
    _before: set[str] = field(default_factory=set)  # `sent` without the hop whose headers are being written

    async def trace(self, event: str, info: Any) -> None:
        """httpx2's `trace` extension: `started` fires just before the first byte of a request is written."""
        if event.endswith(".send_request_headers.started"):  # http11. and http2.
            self._before = set(self.sent)
            self.sent.add(self.method)
        elif event.endswith(".send_request_headers.failed") and isinstance(
            info.get("exception"), httpcore2.LocalProtocolError
        ):
            self.sent = self._before  # the client refused the headers: nothing of this request was written

    def keeps_credential(self, url: str) -> bool:
        """Whether a hop to `url` still carries the connection's credential."""
        return not self.credential_dropped and host_allowed(self.kept_hosts, url)

    def request_to(self, url: str) -> tuple[str, dict[str, str] | None, list[tuple[str, str]] | None]:
        """(url, headers, params) of the next hop, the credential added while it is kept."""
        if self.credential_dropped or not (self.credential_headers or self.credential_query):
            return url, self.headers, self.query
        headers = {**(self.headers or {}), **self.credential_headers} if self.credential_headers else self.headers
        if not self.credential_query:
            return url, headers, self.query
        if self.query is None:  # `params` would replace the URL's own query
            return _with_params(url, self.credential_query), headers, None
        return url, headers, [*self.query, *self.credential_query]

    def drop_body(self) -> None:
        self.json = None
        self.content = None

    def leave_host(self, variants: list[str]) -> None:
        """Remove the credential headers and everything that holds a secret value, before another host."""

        def holds(value: Any) -> bool:
            return redact(value, variants) != value

        if self.headers is not None:
            self.headers = {
                k: v for k, v in self.headers.items() if k.lower() not in CREDENTIAL_HEADERS and not holds(v)
            }
        if self.query is not None:
            kept = [(k, v) for k, v in self.query if not holds(k) and not holds(v)]
            if len(kept) != len(self.query):
                self.query = kept or None  # None keeps the location's own query; {} would erase it
        if self.json is not None and holds(self.json):
            self.json = None
        # a text body, or the body source's bytes, read as text
        if self.content is not None and holds(self.content.decode("utf-8", errors="replace")):
            self.content = None


def _refused(
    response: httpx2.Response, location: str, variants: list[str], message: str, code: str = "redirect_refused"
) -> dict[str, Any]:
    return {
        "status": response.status_code,
        "ok": False,
        "headers": {"location": _header_value("location", location, variants)},
        "error": {"code": code, "message": message},
    }


async def _send(
    client: httpx2.AsyncClient,
    reach: _Reach,
    policy: OutboundPolicy,
    outgoing: _Outgoing,
    chain: list[str],
    max_redirects: int,
    allowed_hosts: list[str] | None,
    answer: Callable[[httpx2.Response], Awaitable[dict[str, Any]]],
    variants: list[str],
) -> dict[str, Any]:
    """Send `outgoing` to `chain[-1]`, follow at most `max_redirects` redirects (each URL is appended to `chain`)
    and return the result. `variants` stays the same for every hop."""
    for hop in range(max_redirects + 1):
        current_url = chain[-1]
        url, headers, params = outgoing.request_to(current_url)
        async with client.stream(
            outgoing.method, url, headers=headers, params=params, json=outgoing.json,
            content=outgoing.content, extensions={"trace": outgoing.trace},
        ) as response:
            location = response.headers.get("location")
            if max_redirects == 0 or response.status_code not in REDIRECT_STATUSES or not location:
                return await answer(response)
            try:
                target_url = urljoin(current_url, location)
                target = urlsplit(target_url)
                target_host, target_port = _origin(target_url)
            except ValueError:
                return _error("redirect_refused", "the redirect location is not a valid URL")
            if (refusal := reach.hop(target_url, policy)) and refusal[0] != "host_not_allowed":
                return _error("redirect_refused", refusal[1])
            if not target_host:
                return _error("redirect_refused", "the redirect location has no valid host")
            if refusal:
                return _refused(response, location, variants, refusal[1], code=refusal[0])
            if hop >= max_redirects:
                return _refused(response, location, variants, "maximum redirects exceeded")
            # Resolve and check addresses at connect time for every hop
            try:
                await policy.resolve_checked(target_host, target_port)
            except OutboundBlocked as exc:
                return _refused(response, location, variants, f"{exc.code}: {exc}")
            # https down to http leaves the host too: what was meant for TLS is not repeated in the clear
            downgrade = target.scheme == "http" and urlsplit(current_url).scheme.lower() == "https"
            kept = outgoing.keeps_credential(target_url)  # before the first drop: the connection allows this host
            allowed = outgoing.kept_hosts and host_allowed(outgoing.kept_hosts, target_url)
            if downgrade or (target_host, target_port) != _origin(current_url):
                listed = {h.strip().lower() for h in allowed_hosts or []}
                if not allowed and (downgrade or (target_host, target_port) != _origin(chain[0])) and target_host not in listed:
                    return _refused(response, location, variants, "redirect host not allowed")
                if kept:  # a service may repeat the key in its location: the next hop writes it itself
                    target_url = _without_params(target_url, [name for name, _ in outgoing.credential_query])
                if _redact_url(target_url, variants) != target_url:
                    return _refused(response, location, variants, "the redirect location holds a secret value")
                outgoing.leave_host(variants)
                client.cookies.clear()  # what a server set is not carried to another host or port
            if response.status_code == 303 or (response.status_code in (301, 302) and outgoing.method == "POST"):
                outgoing.method = "GET"
                outgoing.drop_body()
            if not kept:
                outgoing.credential_dropped = True
            chain.append(target_url)
    raise AssertionError("unreachable: the last hop always returns")


# ------------------------------------------------------------------------------------- the tool


async def http_request(
    ctx: RunContext[RunDeps],
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"],
    url: str | None = None,
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    json: Any = None,
    body: str | None = None,
    timeout_s: Annotated[int, Field(ge=1, le=30)] = 20,
    max_response_bytes: Annotated[int, Field(ge=1, le=HTTP_MAX_REDUCED_RESPONSE_BYTES_CAP)] = 65536,
    drop_response_paths: Annotated[list[Annotated[str, Field(pattern=r"^/")]] | None, Field(max_length=16)] = None,
    body_from_url: HttpBodySource | None = None,
    response_query: HttpResponseQuery | None = None,
    extract_html: HttpExtractHtml | None = None,
    parse_feed: HttpParseFeed | None = None,
    max_redirects: Annotated[int, Field(ge=0, le=5)] = 0,
    redirect_allowed_hosts: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=253)]] | None, Field(max_length=20)
    ] = None,
    connection: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """Send one HTTPS request (see the module docstring)."""
    return await _perform(
        _STRICT, ctx, method, url, headers, query, json, body, timeout_s, max_response_bytes, drop_response_paths,
        body_from_url, response_query, extract_html, parse_feed, max_redirects, redirect_allowed_hosts,
        connection, path,
    )


async def _perform(
    reach: _Reach,
    ctx: RunContext[RunDeps],
    method: str,
    url: str | None,
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    json: Any = None,
    body: str | None = None,
    timeout_s: int = 20,
    max_response_bytes: int = 65536,
    drop_response_paths: list[str] | None = None,
    body_from_url: HttpBodySource | None = None,
    response_query: HttpResponseQuery | None = None,
    extract_html: HttpExtractHtml | None = None,
    parse_feed: HttpParseFeed | None = None,
    max_redirects: int = 0,
    redirect_allowed_hosts: list[str] | None = None,
    connection: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """The one implementation of both tools; `reach` says where it may send. `connection` is http.request's only."""
    if connection is None:
        if url is None or path is not None:
            return _error("connection_target_invalid", "give url, or connection with path or url")
        if refusal := reach.url(url):
            return _error(*refusal)
    if (json is not None and body is not None) or (body_from_url is not None and (json is not None or body is not None)):
        return _error("body_conflict", "send json, body or body_from_url, only one")
    if sum(r is not None for r in (response_query, extract_html, parse_feed)) > 1:
        return _error("reducer_conflict", "give at most one of response_query, extract_html and parse_feed")
    prepared = None
    if connection is not None:
        found = await asyncio.to_thread(
            connection_calls.prepare, ctx.deps, connection=connection, path=path, url=url, headers=headers, query=query)
        if isinstance(found, dict):
            return found
        prepared, url = found, found.url
    reducer = _reducer(ctx, url, response_query, extract_html, parse_feed)
    if reducer is None and max_response_bytes > HTTP_MAX_RESPONSE_BYTES_CAP:
        return _error("max_response_bytes_too_large", "max_response_bytes above 262144 needs a reducer")
    request = {"headers": headers, "query": query, "json": json, "body": body}
    # References were resolved by the guarded call (eap_worker.guarded_call); these are the values it put in, and
    # those of the secrets the run used earlier.
    variants = list(secret_variants(await asyncio.to_thread(secret_values)))
    content: bytes | None = request["body"].encode("utf-8") if request["body"] is not None else None
    if body_from_url is not None:
        source = body_from_url if isinstance(body_from_url, HttpBodySource) else HttpBodySource.model_validate(body_from_url)
        fetched = await _fetch_source(reach, source, timeout_s)
        if isinstance(fetched, dict):
            return fetched
        content, media = fetched
        if not any(k.lower() == "content-type" for k in (request["headers"] or {})):
            request["headers"] = {**(request["headers"] or {}), "Content-Type": media}
    pairs = None if request["query"] is None else list(request["query"].items())
    outgoing = _Outgoing(method, request["headers"], pairs, request["json"], content)
    if prepared is not None:
        outgoing.credential_headers, outgoing.credential_query = prepared.headers, prepared.query
        outgoing.kept_hosts = prepared.kept_hosts
    chain = [url]
    started = time.monotonic()

    answered: list[dict[str, Any]] = []  # the result, once the complete answer was read

    async def answer(response: httpx2.Response) -> dict[str, Any]:
        result = await _answer(response, max_response_bytes, variants, started, drop_response_paths or (), reducer)
        answered.append(to_jsonable_python(result))
        return answered[-1]

    unknown = False
    try:
        policy = reach.policy()
        async with new_client(policy, float(timeout_s)) as client:
            async with asyncio.timeout(timeout_s):
                result = await _send(
                    client, reach, policy, outgoing, chain, max_redirects, redirect_allowed_hosts, answer, variants)
    except Exception as exc:  # noqa: BLE001 - classified; the exception text is never returned
        code = _failure_code(exc)
        log.warning("http.request failed code=%s sent=%s error_type=%s", code, bool(outgoing.sent), type(exc).__name__)
        if answered:  # only closing the response or the connection failed: the answer stands
            result = answered[-1]
        else:
            result = _error(code, _FAILURES[code])
            unknown = any(map(_writes, outgoing.sent))
    if unknown:
        # Raised outside the handler, so it carries no exception that could quote the URL. guarded_call puts the
        # ledger's key on it; this one is the key of a run recorded before there was a ledger.
        raise SideEffectOutcomeUnknown(f"{getattr(ctx.deps, 'run_id', None)}:{getattr(ctx, 'tool_call_id', None)}")
    if len(chain) > 1:
        result["redirected_from"] = [_redact_url(u, variants) for u in chain]
    return result


async def http_request_unsafe(ctx: RunContext[RunDeps], **arguments: Any) -> dict[str, Any]:
    """Send one request to an operator-listed internal host (see the module docstring)."""
    return await _perform(_UNSAFE, ctx, **arguments)


# The arguments are http.request's own, taken from it so the two cannot differ; without a connection, so `url`
# is required.
_CONNECTION_ARGUMENTS = ("connection", "path")
_signature = inspect.signature(http_request)
http_request_unsafe.__signature__ = _signature.replace(parameters=[  # type: ignore[attr-defined]
    p.replace(default=inspect.Parameter.empty, annotation="str") if name == "url" else p
    for name, p in _signature.parameters.items() if name not in _CONNECTION_ARGUMENTS
])
http_request_unsafe.__annotations__ = {
    **{k: v for k, v in http_request.__annotations__.items() if k not in _CONNECTION_ARGUMENTS}, "url": "str"}


def register_http_tool(registry: ToolRegistry) -> None:
    registry.register(TOOL_DECLARATIONS[TOOL_ID], http_request, approval_summary=http_request_summary)
    registry.register(TOOL_DECLARATIONS[UNSAFE_TOOL_ID], http_request_unsafe, approval_summary=http_request_summary)


__all__ = ["http_request", "http_request_unsafe", "register_http_tool"]
