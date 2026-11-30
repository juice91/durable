"""Request URLs in log records: whichever library logs one, the query, fragment and user info are removed."""

from __future__ import annotations

import logging

import httpx2
import pytest

from eap_observability import install_log_url_redaction

VALUE = "FAKE-query-value-8c21"


@pytest.fixture(autouse=True)
def installed():
    before = logging.getLogRecordFactory()
    logging.setLogRecordFactory(logging.LogRecord)
    install_log_url_redaction()
    yield
    logging.setLogRecordFactory(before)


def messages(caplog) -> str:
    formatter = logging.Formatter("%(name)s %(message)s")
    return "\n".join(formatter.format(record) for record in caplog.records)


def test_the_http_client_request_log_has_no_query(caplog):
    caplog.set_level(logging.INFO)
    transport = httpx2.MockTransport(lambda r: httpx2.Response(200))
    with httpx2.Client(transport=transport) as client:
        client.get("https://api.example.com/v1/x", params={"token": VALUE, "q": "a b'c"})
    text = messages(caplog)
    assert VALUE not in text and "a+b" not in text
    assert 'HTTP Request: GET https://api.example.com/v1/x?[REDACTED] "HTTP/1.1 200 OK"' in text


@pytest.mark.parametrize("msg, args", [
    ("Redirecting %s -> %s", (f"https://a.example/x?t={VALUE}", f"/y?t={VALUE}")),
    ('%s://%s:%s "%s %s %s" %s', ("https", "a.example", 443, "GET", f"/p?t={VALUE}", "HTTP/1.1", 200)),
    (f"failed for url 'https://a.example/p?t={VALUE}'", ()),
    ("open https://a.example/p#access_token=%s", (VALUE,)),
    ("%s?%s", ("https://a.example/p", f"t={VALUE}")),
    ("connecting to %s", (f"https://user:{VALUE}@a.example/p",)),
    ("retrying %r", (httpx2.URL(f"https://a.example/p?t={VALUE}"),)),
    ("failed: %s", (ValueError(f"bad answer from wss://a.example/s?t={VALUE}"),)),
    ("%(where)s", ({"where": f"https://a.example/p?t={VALUE}"},)),
])
def test_a_url_in_any_log_record_loses_its_query(caplog, msg, args):
    caplog.set_level(logging.DEBUG)
    logging.getLogger("some.library.child").info(msg, *args)
    text = messages(caplog)
    assert VALUE not in text and "[REDACTED]" in text, text


def test_a_traceback_that_names_a_url_loses_its_query(caplog):
    try:
        httpx2.Response(401, request=httpx2.Request("GET", f"https://a.example/p?t={VALUE}")).raise_for_status()
    except httpx2.HTTPStatusError:
        logging.getLogger("some.library").exception("request failed")
    text = messages(caplog)
    assert VALUE not in text and "HTTPStatusError" in text and "https://a.example/p?[REDACTED]" in text


@pytest.mark.parametrize("msg, args", [
    ("is this a question? yes and/or no #%d", (3,)),
    ("run %s took %.1f ms at https://a.example/p", ("r1", 2.5)),
    ('%s - "%s %s HTTP/%s" %d', ("1.2.3.4", "GET", "/health", "1.1", 200)),
])
def test_a_record_without_a_query_is_left_as_it_was(caplog, msg, args):
    caplog.set_level(logging.INFO)
    logging.getLogger("some.library").info(msg, *args)
    (record,) = caplog.records
    assert record.msg == msg and record.args == args


def test_the_arguments_keep_their_places(caplog):
    """A formatter that unpacks `args` (uvicorn's access log) still gets every one."""
    caplog.set_level(logging.INFO)
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "1.2.3.4", "GET", f"/h?t={VALUE}", "1.1", 200)
    (record,) = caplog.records
    assert record.args == ("1.2.3.4", "GET", "/h?[REDACTED]", "1.1", 200)


def test_installing_twice_wraps_once():
    first = logging.getLogRecordFactory()
    install_log_url_redaction()
    assert logging.getLogRecordFactory() is first
