"""MCP OAuth settings and the startup refusal. Off by default."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from eap_api.app import create_app
from eap_api.mcp_oauth_settings import McpOAuthConfigError, McpOAuthSettings, check_oauth_startup, oauth_enabled

from .run_helpers import PG_URL, requires_pg

BASE = "https://durable.example.test"


def test_it_is_off_by_default_and_the_defaults_are_the_designed_ones():
    s = McpOAuthSettings.from_env({})
    assert s.enabled is False and oauth_enabled({}) is False
    assert (s.access_token_seconds, s.refresh_idle_days, s.grant_max_days) == (900, 30, 90)
    assert (s.max_grants_per_tenant, s.user_code_seconds, s.requests_per_ip_per_minute) == (200, 600, 60)
    assert s.max_scopes == frozenset({"mcp", "architect"})


def test_issuer_and_resource_come_from_the_external_base_url():
    s = McpOAuthSettings.from_env({"EAP_EXTERNAL_BASE_URL": BASE + "/"})
    assert s.resource == f"{BASE}/api/v1/mcp"
    assert s.issuer == f"{BASE}/api/v1/mcp-oauth"
    assert s.protected_resource_metadata_url == f"{BASE}/.well-known/oauth-protected-resource/api/v1/mcp"


def test_enabled_without_production_refuses_to_start():
    env = {"EAP_MCP_OAUTH_ENABLED": "true", "EAP_EXTERNAL_BASE_URL": BASE}
    with pytest.raises(RuntimeError, match="EAP_MCP_OAUTH_ENABLED needs EAP_AUTH_MODE=production and EAP_EXTERNAL_BASE_URL"):
        check_oauth_startup(env, auth_mode="dev")


def test_enabled_without_a_base_url_refuses_to_start():
    with pytest.raises(McpOAuthConfigError):
        check_oauth_startup({"EAP_MCP_OAUTH_ENABLED": "true"}, auth_mode="production")


def test_enabled_with_production_and_a_base_url_starts():
    check_oauth_startup({"EAP_MCP_OAUTH_ENABLED": "true", "EAP_EXTERNAL_BASE_URL": BASE}, auth_mode="production")


def test_a_cap_without_mcp_or_architect_refuses_to_start():
    env = {"EAP_MCP_OAUTH_ENABLED": "true", "EAP_EXTERNAL_BASE_URL": BASE}
    for cap in ("architect", "mcp", "manage"):
        with pytest.raises(McpOAuthConfigError, match="EAP_MCP_OAUTH_MAX_SCOPES"):
            check_oauth_startup({**env, "EAP_MCP_OAUTH_MAX_SCOPES": cap}, auth_mode="production")


def test_the_client_admins_are_a_space_separated_list_of_subjects():
    assert McpOAuthSettings.from_env({}).client_admins == frozenset()
    s = McpOAuthSettings.from_env({"EAP_MCP_OAUTH_CLIENT_ADMINS": "zitadel:a  zitadel:b"})
    assert s.client_admins == frozenset({"zitadel:a", "zitadel:b"})


def test_off_never_refuses():
    check_oauth_startup({}, auth_mode="dev")


@requires_pg
def test_the_app_refuses_to_start_with_oauth_on_under_the_dev_bearer(monkeypatch):
    monkeypatch.setenv("EAP_MCP_OAUTH_ENABLED", "true")
    monkeypatch.setenv("EAP_EXTERNAL_BASE_URL", BASE)
    with pytest.raises(RuntimeError, match="EAP_MCP_OAUTH_ENABLED needs"):
        with TestClient(create_app(database_url=PG_URL)):
            pass
