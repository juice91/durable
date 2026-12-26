"""Where a credential may be sent. Every value here is obviously fake."""

import traceback
from ipaddress import ip_address
from urllib.parse import unquote

import httpx2
import pytest

from eap_connections import (
    ApiTokenAuth,
    BasicAuth,
    ConnectionConfigError,
    NoAuth,
    Target,
    host_allowed,
    request_url,
    resolve_target,
)


def target(base="https://api.x.com", hosts=None) -> Target:
    config = {} if hosts is None else {"allowed_hosts": hosts}
    return resolve_target("custom", "api_token", base, config)


def refused(code, call, *args):
    with pytest.raises(ConnectionConfigError) as e:
        call(*args)
    assert e.value.code == code
    return e.value


@pytest.mark.parametrize(
    ("base", "path", "want"),
    [
        ("https://api.x.com", "/v1/a", "https://api.x.com/v1/a"),
        ("https://api.x.com/v1/", "/a?b=1", "https://api.x.com/v1/a?b=1"),
        ("https://api.x.com/", "/", "https://api.x.com/"),
        ("https://api.x.com/v1", "/a?b=1&b=2&q=../x", "https://api.x.com/v1/a?b=1&b=2&q=../x"),
        ("https://api.x.com", "/g%2Fp/file.tar.gz", "https://api.x.com/g%2Fp/file.tar.gz"),
        ("https://api.x.com", "/@evil.com", "https://api.x.com/@evil.com"),
        ("https://api.x.com", "/search?q=新聞", "https://api.x.com/search?q=新聞"),
    ],
)
def test_the_path_is_joined_to_the_base_url(base, path, want):
    got = request_url(target(base), path, None)
    assert got == want
    assert httpx2.URL(got).host == "api.x.com"


@pytest.mark.parametrize(
    "path",
    [
        "a", "", "//evil.com/a", "https://evil.com", "/../a", "/a/..", "/./a", "/%2e%2e/a", "/%2E%2E/a", "/.%2e/a",
        "/%252e%252e/a", "/%25252e%25252e/a", "/..%2fa", "/a%2f..%2fb", "/..;/a", "/a\\b", "/a%5cb", "/a%255cb",
        "/a\tb", "/a\nb", "/a\rb", "/a b", "/a\x00b", "/a%00b", "/a%0d%0ab", "/a\u2028b", "/a#frag", "/%c0%ae%c0%ae/a",
    ],
)
def test_a_path_that_could_leave_the_base_is_refused(path):
    refused("connection_target_invalid", request_url, target("https://api.x.com/v1"), path, None)


def test_neither_or_both_of_path_and_url_is_refused():
    refused("connection_target_invalid", request_url, target(), None, None)
    refused("connection_target_invalid", request_url, target(), "/a", "https://api.x.com/a")


@pytest.mark.parametrize(
    "url",
    [
        "https://api.x.com/a", "HTTPS://API.X.COM/a", "https://api.x.com:443/a", "https://api.x.com?b=1",
        "https://api.x.com",
    ],
)
def test_a_url_on_an_allowed_host_is_kept_as_written(url):
    assert request_url(target(), None, url) == url
    assert host_allowed(["api.x.com"], url)
    real = httpx2.URL(url)
    assert (real.host, real.port or 443, real.scheme) == ("api.x.com", 443, "https")


@pytest.mark.parametrize(
    "url",
    [
        "http://api.x.com/a", "ftp://api.x.com/a", "//api.x.com/a", "api.x.com/a", "/a", "", "https://", "https:///a",
        "https:api.x.com/a", "https:/api.x.com/a",
        "https://api.x.com:8443/a", "https://api.x.com:/a", "https://api.x.com:99999/a", "https://api.x.com:4x3/a",
        "https://api.x.com.evil.com/a", "https://evilapi.x.com/a", "https://x.com/a", "https://api.x.com-evil.com/a",
        "https://u:p@api.x.com/a", "https://u@api.x.com/a", "https://@api.x.com/a", "https://api.x.com@evil.com/a",
        "https://evil.com#@api.x.com/a", "https://evil.com?@api.x.com", "https://api.x.com./a", "https://.api.x.com/a",
        "https://api..x.com/a", "https://api.x.com%2eevil.com/a", "https://api%2ex%2ecom/a",
        "https://api.x.com\\@evil.com/a", "https://api.x.com/\\evil.com", "https://api.x.com\t.evil.com/a",
        "https://api.x.\ncom/a", " https://api.x.com/a", "https://api.x.com/a ", "https://api.x.com/a\x00",
        "https://api。x。com/a", "https://ａpi.x.com/a", "https://api.x.cоm/a", "https://[::1]/a", "https://[api.x.com]/a",
    ],
)
def test_a_url_outside_the_allowed_hosts_is_refused(url):
    refused("connection_host_refused", request_url, target(), None, url)
    assert not host_allowed(["api.x.com"], url)


@pytest.mark.parametrize(
    "url",
    [
        "https://api.x.com/../a", "https://api.x.com/%2e%2e/a", "https://api.x.com/%252e%252e/a",
        "https://api.x.com/a#frag",
    ],
)
def test_a_url_is_refused_for_what_follows_an_allowed_host_too(url):
    refused("connection_host_refused", request_url, target(), None, url)


def test_a_refusal_repeats_nothing_of_the_input():
    error = refused("connection_host_refused", request_url, target(), None, "https://u:fake-pass-9@evil.example/a")
    assert "fake-pass-9" not in f"{error!r} {error}" and "evil" not in f"{error!r} {error}"
    assert error.__context__ is None or error.__suppress_context__


def test_an_entry_is_a_host_or_a_host_and_port_without_case():
    got = target("https://api.x.com", ["API.x.com", "files.x.com:8443", "cdn.x.com:443"])
    assert got.allowed_hosts == {"api.x.com", "files.x.com:8443", "cdn.x.com"}
    assert request_url(got, None, "https://Files.X.com:8443/a")
    assert request_url(got, None, "https://cdn.x.com/a")
    refused("connection_host_refused", request_url, got, None, "https://files.x.com/a")


def test_the_allowed_hosts_default_to_the_base_urls_host():
    assert target("https://API.x.com/v1").allowed_hosts == {"api.x.com"}
    assert target("https://x.internal:8443").allowed_hosts == {"x.internal:8443"}


def test_a_path_is_refused_when_the_allowed_hosts_leave_out_the_base():
    refused("connection_host_refused", request_url, target(hosts=["files.x.com"]), "/a", None)


def test_ipv6_compares_by_address_and_only_when_listed():
    got = target("https://[2001:DB8:0:0::1]:8443")
    assert got.allowed_hosts == {"[2001:db8::1]:8443"}
    url = request_url(got, "/a", None)
    assert (ip_address(httpx2.URL(url).host), httpx2.URL(url).port) == (ip_address("2001:db8::1"), 8443)
    assert request_url(got, None, "https://[2001:db8::1]:8443/a")
    refused("connection_host_refused", request_url, got, None, "https://[2001:db8::2]:8443/a")
    refused("connection_host_refused", request_url, got, None, "https://[2001:db8::1%25en0]:8443/a")


@pytest.mark.parametrize(
    "entry", ["", "https://x.com", "x.com/", "x.com.", "*.x.com", "u@x.com", "x.com:0", "x.com:70000", "ｘ.com", "[::1", 7]
)
def test_an_allowed_host_that_is_not_a_host_is_refused(entry):
    refused("connection_target_invalid", resolve_target, "custom", "api_token", "https://api.x.com", {"allowed_hosts": [entry]})


@pytest.mark.parametrize("hosts", [[], "api.x.com", {}])
def test_an_allowed_hosts_that_is_not_a_list_of_hosts_is_refused(hosts):
    refused("connection_target_invalid", resolve_target, "custom", "api_token", "https://api.x.com", {"allowed_hosts": hosts})


@pytest.mark.parametrize(
    "base",
    [
        None, "", "http://api.x.com", "https://u:p@api.x.com", "https://api.x.com?a=1", "https://api.x.com#a",
        "https://api.x.com/v1/../a", "https://api.x.com./", "https://api.x.com\\a", "api.x.com",
    ],
)
def test_a_base_url_that_is_not_a_plain_https_url_is_refused(base):
    refused("connection_target_invalid", resolve_target, "custom", "api_token", base, {})


def test_a_custom_service_reads_everything_from_the_row():
    got = resolve_target(
        "custom", "api_token", "https://api.x.com",
        {"auth": {"in": "query", "name": "api_key"}, "test": {"method": "GET", "path": "/me"}, "provider": "custom"},
    )
    assert got.auth == ApiTokenAuth(mode="api_token", place="query", name="api_key")
    assert got.test is not None and (got.test.method, got.test.path) == ("GET", "/me")
    assert got.optional == frozenset()
    basic = resolve_target("acme_catalog", "basic", "https://api.x.com", {"auth": {"username": "u"}})
    assert basic.auth == BasicAuth(mode="basic", username="u")
    assert resolve_target("custom", "none", "https://api.x.com", {}).auth == NoAuth(mode="none")


@pytest.mark.parametrize("kind", ["oauth2_client_credentials", "oauth2_authorization_code", "magic", ""])
def test_a_kind_a_step_cannot_use_is_unsupported(kind):
    refused("connection_mode_unsupported", resolve_target, "custom", kind, "https://api.x.com", {})


@pytest.mark.parametrize(
    "config",
    [
        {"auth": "header"}, {"auth": {"mode": "basic"}}, {"auth": {"in": "body"}}, {"auth": {"surprise": "fake-value-9"}},
        {"auth": {"name": "Host"}}, {"auth": {"name": "a b"}}, {"auth": {"prefix": "a\nb"}},
        {"test": {"method": "GET", "path": "//evil.com"}}, {"test": {"method": "GE T", "path": "/a"}}, {"test": "x"},
    ],
)
def test_config_that_is_not_valid_is_refused_without_repeating_it(config):
    error = refused("connection_target_invalid", resolve_target, "custom", "api_token", "https://api.x.com", config)
    assert "fake-value-9" not in f"{error!r} {error}"
    assert error.__context__ is None or error.__suppress_context__


def test_the_shipped_definition_fills_in_what_a_row_leaves_out():
    got = resolve_target("github", "api_token", None, {})
    assert got.base_url == "https://api.github.com"
    assert got.allowed_hosts == {"api.github.com"}
    assert got.auth == ApiTokenAuth(mode="api_token")
    assert got.optional == {"token"}
    assert got.test is not None and got.test.path == "/rate_limit"


def test_a_definition_with_its_own_base_url_follows_the_host_given():
    got = resolve_target("github", "api_token", "https://git.corp.example/api/v3", {})
    assert got.allowed_hosts == {"git.corp.example"}
    refused("connection_host_refused", request_url, got, None, "https://api.github.com/a")


def test_a_connection_narrows_a_definitions_hosts_and_never_widens_them():
    assert resolve_target("github", "api_token", None, {"allowed_hosts": ["API.github.com"]}).allowed_hosts == {"api.github.com"}
    refused(
        "connection_host_refused", resolve_target, "github", "api_token", None,
        {"allowed_hosts": ["api.github.com", "evil.example"]},
    )


def test_a_kind_that_differs_from_the_definitions_is_refused():
    refused("connection_target_invalid", resolve_target, "github", "basic", None, {})


def test_an_unknown_service_is_read_from_the_row_like_a_custom_one():
    assert resolve_target("acme_catalog", "none", "https://api.x.com", {}).optional == frozenset()


def test_nothing_the_path_rules_accept_decodes_to_a_dot_segment_for_the_client():
    url = httpx2.URL(request_url(target(), "/a/b%2Fc", None))
    assert ".." not in unquote(url.raw_path.decode()).split("/")


@pytest.mark.parametrize(
    "config_with",
    [
        lambda value: {"auth": {"token": value}},
        lambda value: {"auth": {"name": value}},
        lambda value: {"auth": {"in": value}},
        lambda value: {"test": {"method": value, "path": "/a"}},
        lambda value: {"test": {"method": "GET", "path": "/a", "token": value}},
    ],
)
def test_a_value_pasted_into_config_is_nowhere_in_the_error_or_its_context(config_with):
    # Built at run time, so no source line of the traceback holds it. The space makes it a bad header name too.
    value = " ".join(["fake", "pasted", str(9) * 6])
    with pytest.raises(ConnectionConfigError) as e:
        resolve_target("custom", "api_token", "https://api.x.com", config_with(value))
    shown = "".join(traceback.format_exception(e.value)) + repr(e.value) + repr(e.value.__context__)
    assert value not in shown
