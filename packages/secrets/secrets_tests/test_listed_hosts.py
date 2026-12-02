"""`OutboundPolicy.for_listed_hosts`: the reach of `http.request_unsafe`. Only the listed hosts (a `host:port` entry,
only that port), over http or https, whatever address they have; and the start-up warning that names them."""

import asyncio
import logging

import pytest

from eap_secrets.outbound import OutboundBlocked, OutboundPolicy, log_unsafe_hosts_warning

LOGGER = "eap_secrets.outbound"


def private(entries):
    async def resolver(host: str, port: int) -> list[str]:
        return ["10.1.2.3"]

    return OutboundPolicy.for_listed_hosts(entries, resolver=resolver)


def refusal(policy: OutboundPolicy, url: str) -> str | None:
    try:
        asyncio.run(policy.check(url))
    except OutboundBlocked as exc:
        return exc.code
    return None


@pytest.mark.parametrize("url", [
    "http://erp.test.svc:8069/x", "https://erp.test.svc/x", "http://ERP.test.svc./x", "http://10.0.0.5/x",
    "http://[fd00::7]:80/x", "http://db.internal:5000/x",
])
def test_a_listed_host_may_use_http_or_https_and_a_private_address(url):
    policy = private(["erp.test.svc", "10.0.0.5", "fd00::7", "db.internal:5000"])
    assert refusal(policy, url) is None


@pytest.mark.parametrize("url", [
    "http://api.example.com/x", "https://api.example.com/x", "http://sub.erp.test.svc/x",
    "http://erp.test.svc.evil.example/x", "http://10.0.0.6/x", "http://db.internal/x", "http://db.internal:5001/x",
    "https://v6.internal/x", "http://[fd00::7]:81/x",
])
def test_every_other_host_and_port_is_refused_before_any_lookup(url):
    policy = private(["erp.test.svc", "10.0.0.5", "[fd00::7]:80", "db.internal:5000"])
    assert refusal(policy, url) == "url_host_not_allowed"


def test_the_address_check_at_connect_time_holds_to_the_list_too():
    policy = private(["db.internal:5000"])
    assert asyncio.run(policy.resolve_checked("db.internal", 5000)) == ["10.1.2.3"]
    for host, port in (("db.internal", 5001), ("other.internal", 5000)):
        with pytest.raises(OutboundBlocked) as refused:
            asyncio.run(policy.resolve_checked(host, port))
        assert refused.value.code == "url_host_not_allowed"


def test_an_empty_list_reaches_nothing_and_the_dev_allowlist_is_not_read(monkeypatch):
    monkeypatch.setenv("EAP_MCP_DEV_ALLOW_HOSTS", "erp.test.svc")
    assert refusal(private([]), "http://erp.test.svc/x") == "url_host_not_allowed"


@pytest.mark.parametrize("entry", ["http://erp.test.svc", "erp.test.svc/x", "erp:port", "erp:0", "erp:70000", "a b", ":80",
                                   "[fd00::7]x", "user@erp"])
def test_a_malformed_entry_is_refused_without_repeating_it(entry):
    with pytest.raises(ValueError) as bad:
        OutboundPolicy.for_listed_hosts([entry])
    assert "EAP_HTTP_UNSAFE_ALLOW_HOSTS" in str(bad.value) and entry not in str(bad.value)


@pytest.mark.parametrize("production", [False, True])
def test_the_start_up_warning_names_the_hosts_and_the_risk(production, caplog):
    with caplog.at_level(logging.DEBUG, LOGGER):
        log_unsafe_hosts_warning([], production=production)
        assert caplog.records == []
        log_unsafe_hosts_warning(["erp.test.svc:8069", "10.0.0.5"], production=production)
    (record,) = caplog.records
    message = record.getMessage()
    assert record.levelno == logging.WARNING
    assert "EAP_HTTP_UNSAFE_ALLOW_HOSTS" in message and "10.0.0.5, erp.test.svc:8069" in message
    assert "http.request_unsafe" in message and "plaintext" in message and "private addresses" in message
    assert ("EAP_AUTH_MODE=production" in message) is production
