"""The start-up warning for a non-empty EAP_MCP_DEV_ALLOW_HOSTS: it names the hosts and the risk, louder in
production, and never refuses to start."""

import logging

import pytest

from eap_secrets.outbound import log_dev_allow_hosts_warning

LOGGER = "eap_secrets.outbound"


@pytest.mark.parametrize("value", [None, "", " , "])
def test_an_empty_list_says_nothing(value, caplog):
    env = {} if value is None else {"EAP_MCP_DEV_ALLOW_HOSTS": value}
    with caplog.at_level(logging.DEBUG, LOGGER):
        log_dev_allow_hosts_warning(production=True, env=env)
    assert caplog.records == []


@pytest.mark.parametrize("production", [False, True])
def test_one_warning_names_the_hosts_and_the_risk(production, caplog):
    env = {"EAP_MCP_DEV_ALLOW_HOSTS": "Odoo.dev.example, 127.0.0.1"}
    with caplog.at_level(logging.DEBUG, LOGGER):
        log_dev_allow_hosts_warning(production=production, env=env)
    (record,) = caplog.records
    message = record.getMessage()
    assert record.levelno == logging.WARNING
    assert "EAP_MCP_DEV_ALLOW_HOSTS" in message and "127.0.0.1, odoo.dev.example" in message
    assert "http" in message and "private addresses" in message and "tool calls and MCP servers" in message
    assert ("EAP_AUTH_MODE=production" in message) is production
    assert ("development and test deployments" in message) is production
