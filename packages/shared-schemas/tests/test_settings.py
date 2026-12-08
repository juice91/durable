"""The settings registry (eap_schemas.settings): one declaration per variable, one parser, one failure rule."""

from __future__ import annotations

import pytest

from eap_schemas import settings
from eap_schemas.settings import Setting, SettingError, SettingsError, parse


def _setting(kind: str = "int", **kwargs) -> Setting:
    base = dict(name="EAP_X", default=7, processes=("api",), tier="tuning", section="Test", description="A test setting.")
    return Setting(kind=kind, **{**base, **kwargs})


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_unset_or_blank_is_the_default(raw) -> None:
    assert parse(_setting(minimum=1), raw) == 7


def test_values_are_stripped() -> None:
    assert parse(_setting(minimum=1, maximum=100), " 42\n") == 42
    assert parse(_setting("str", default=None), "  host:1 ") == "host:1"


@pytest.mark.parametrize("raw", ["0", "101", "-1", "1.5", "+5", "1_0", "٣", "many", "0x10"])
def test_an_int_outside_its_rule_is_refused(raw) -> None:
    with pytest.raises(SettingError) as refused:
        parse(_setting(minimum=1, maximum=100), raw)
    assert str(refused.value) == "EAP_X must be a whole number from 1 to 100"
    assert refused.value.name == "EAP_X"


def test_an_int_with_only_a_minimum_names_it() -> None:
    with pytest.raises(SettingError, match="^EAP_X must be a whole number, 1 or more$"):
        parse(_setting(minimum=1), "0")


def test_words_are_accepted_in_place_of_a_number() -> None:
    setting = _setting(minimum=1, maximum=10, words=("off", "keep"))
    assert parse(setting, "OFF") == "off"
    assert parse(setting, "keep") == "keep"
    with pytest.raises(SettingError, match="^EAP_X must be a whole number from 1 to 10, or 'off' or 'keep'$"):
        parse(setting, "never")


@pytest.mark.parametrize("raw,value", [("0.5", 0.5), ("1e3", 1000.0), ("3", 3.0), (".25", 0.25)])
def test_a_float_value(raw, value) -> None:
    assert parse(_setting("float", default=1.0, above=0), raw) == value


@pytest.mark.parametrize("raw", ["0", "-1", "nan", "inf", "1e999", "1_0", "five"])
def test_a_float_that_must_be_positive(raw) -> None:
    with pytest.raises(SettingError, match="^EAP_X must be a number greater than 0$"):
        parse(_setting("float", default=1.0, above=0), raw)


def test_a_float_with_a_minimum_accepts_it() -> None:
    assert parse(_setting("float", default=None, minimum=0), "0") == 0.0
    with pytest.raises(SettingError, match="^EAP_X must be a number, 0 or more$"):
        parse(_setting("float", default=None, minimum=0), "-0.1")


@pytest.mark.parametrize("raw,value", [("1", True), ("TRUE", True), ("yes", True), ("on", True),
                                       ("0", False), ("False", False), ("no", False), ("off", False)])
def test_bool_words(raw, value) -> None:
    assert parse(_setting("bool", default=False), raw) is value


def test_a_misspelt_bool_is_refused() -> None:
    with pytest.raises(SettingError, match="^EAP_X must be one of 1/0, true/false, yes/no or on/off$"):
        parse(_setting("bool", default=False), "ture")


def test_choices_ignore_case_and_return_the_declared_spelling() -> None:
    setting = _setting("choice", default="on", choices=("on", "off"))
    assert parse(setting, "OFF") == "off"
    with pytest.raises(SettingError, match="^EAP_X must be one of 'on' or 'off'$"):
        parse(setting, "maybe")


@pytest.mark.parametrize("kind,extra", [
    ("int", {"minimum": 1}), ("float", {"above": 0}), ("bool", {}), ("choice", {"choices": ("a", "b")}),
])
def test_a_refusal_never_echoes_the_value(kind, extra) -> None:
    secret = "sk-fake-secret-value"
    with pytest.raises(SettingError) as refused:
        parse(_setting(kind, secret=True, **extra), secret)
    assert secret not in str(refused.value) and secret not in repr(refused.value)


def test_get_reads_the_given_environment() -> None:
    assert settings.get("EAP_WORKFLOW_MAX_DEPTH", {}) == 5
    assert settings.get("EAP_WORKFLOW_MAX_DEPTH", {"EAP_WORKFLOW_MAX_DEPTH": "2"}) == 2


def test_get_reads_the_process_environment_by_default(monkeypatch) -> None:
    monkeypatch.setenv("EAP_WORKFLOW_MAX_DEPTH", "3")
    assert settings.get("EAP_WORKFLOW_MAX_DEPTH") == 3


def test_an_undeclared_name_is_a_programming_error() -> None:
    with pytest.raises(KeyError):
        settings.get("EAP_NOT_DECLARED", {})


def test_validate_reports_every_bad_setting_of_the_process_without_values() -> None:
    env = {"EAP_WORKFLOW_MAX_DEPTH": "99", "EAP_API_DB_POOL_SIZE": "sk-fake-secret"}
    with pytest.raises(SettingsError) as refused:
        settings.validate("api", env)
    message = str(refused.value)
    assert "EAP_WORKFLOW_MAX_DEPTH must be a whole number from 1 to 10" in message
    assert "EAP_API_DB_POOL_SIZE must be a whole number from 1 to 1000" in message
    assert "sk-fake-secret" not in message
    assert [e.name for e in refused.value.errors] == sorted(env, key=settings.names().index)
    assert isinstance(refused.value, ValueError)


def test_validate_ignores_the_settings_of_other_processes() -> None:
    settings.validate("api", {"EAP_DBOS_SYS_POOL_SIZE": "none"})  # the worker's
    with pytest.raises(SettingsError, match="EAP_DBOS_SYS_POOL_SIZE"):
        settings.validate("worker", {"EAP_DBOS_SYS_POOL_SIZE": "none"})


@pytest.mark.parametrize("process", ["api", "worker"])
def test_an_empty_environment_is_valid(process) -> None:
    settings.validate(process, {})


# --------------------------------------------------------------------------- the catalogue itself


def test_every_declaration_is_complete_and_unique() -> None:
    names = [s.name for s in settings.SETTINGS]
    assert len(names) == len(set(names))
    for s in settings.SETTINGS:
        assert s.tier in ("deploy", "tuning", "dev"), s.name
        assert s.kind in ("str", "int", "float", "bool", "choice"), s.name
        assert s.processes and set(s.processes) <= set(settings.PROCESSES), s.name
        assert s.description.endswith("."), s.name
        assert "\n" not in s.description and s.section, s.name
        assert (s.kind == "choice") == bool(s.choices), s.name


def test_every_default_satisfies_its_own_rule() -> None:
    for s in settings.SETTINGS:
        if s.default is not None:
            text = {True: "1", False: "0"}.get(s.default, str(s.default)) if s.kind == "bool" else str(s.default)
            assert parse(s, text) == s.default, s.name


@pytest.mark.parametrize("name", [
    "EAP_SECRETS_KEY", "EAP_SECRETS_OLD_KEYS", "EAP_DATABASE_URL", "EAP_DBOS_URL", "DBOS_SYSTEM_DATABASE_URL",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "EAP_LITELLM_API_KEY", "EAP_BLOB_S3_SECRET_KEY",
    "EAP_ZITADEL_MACHINE_KEY", "EAP_LOCAL_AUTH_SIGNING_KEY", "EAP_LOCAL_ADMIN_INITIAL_PASSWORD",
])
def test_credentials_are_marked_secret(name) -> None:
    assert settings.declared(name).secret


def test_the_mcp_oauth_settings_are_declared_with_their_defaults_and_bounds() -> None:
    assert settings.get("EAP_MCP_OAUTH_ENABLED", {}) is False
    assert settings.get("EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS", {}) == 900
    assert settings.get("EAP_MCP_OAUTH_REFRESH_IDLE_DAYS", {}) == 30
    assert settings.get("EAP_MCP_OAUTH_GRANT_MAX_DAYS", {}) == 90
    assert settings.get("EAP_MCP_OAUTH_MAX_GRANTS_PER_TENANT", {}) == 200
    assert settings.get("EAP_MCP_OAUTH_USER_CODE_SECONDS", {}) == 600
    assert settings.get("EAP_MCP_OAUTH_REQUESTS_PER_IP_PER_MINUTE", {}) == 60
    assert settings.get("EAP_MCP_OAUTH_MAX_SCOPES", {}) == "mcp architect"
    assert settings.get("EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS", {"EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS": "900"}) == 900
    with pytest.raises(SettingError):
        settings.get("EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS", {"EAP_MCP_OAUTH_ACCESS_TOKEN_SECONDS": "30"})


def test_the_mcp_oauth_scope_cap_allows_only_mcp_architect_and_manage() -> None:
    name = "EAP_MCP_OAUTH_MAX_SCOPES"
    assert settings.get(name, {name: "mcp architect manage"}) == "mcp architect manage"
    for bad in ("mcp architect approvals:own", "publish", "mcp,architect"):
        with pytest.raises(SettingError, match="^EAP_MCP_OAUTH_MAX_SCOPES must be a space-separated list of"):
            settings.get(name, {name: bad})
