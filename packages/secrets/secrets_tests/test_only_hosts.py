"""An outbound policy narrowed to named hosts (connected accounts: a provider definition's hosts)."""

from __future__ import annotations

import pytest

from eap_secrets.outbound import OutboundBlocked, OutboundPolicy


def test_only_the_named_hosts_pass():
    policy = OutboundPolicy(only_hosts={"api.example.com"})
    assert policy.check_url("https://api.example.com/token").host == "api.example.com"
    assert policy.check_url("https://API.example.com./token").host == "api.example.com"
    for url in ("https://other.example.com/", "https://api.example.com.evil.test/", "https://93.184.216.34/"):
        with pytest.raises(OutboundBlocked) as caught:
            policy.check_url(url)
        assert caught.value.code == "url_host_not_allowed"


def test_the_named_hosts_still_need_https_and_a_public_address():
    policy = OutboundPolicy(only_hosts={"api.example.com"}, dev_allow_hosts=[])
    with pytest.raises(OutboundBlocked):
        policy.check_url("http://api.example.com/")


def test_an_empty_list_allows_nothing():
    with pytest.raises(OutboundBlocked):
        OutboundPolicy(only_hosts=()).check_url("https://api.example.com/")
