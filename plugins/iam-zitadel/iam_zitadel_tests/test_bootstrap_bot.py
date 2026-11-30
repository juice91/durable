"""`--bot-app`: the confidential web application of the Bot API server, made only on request. Its client secret goes to
a new file only the operator can read, never to stdout or the log."""

import asyncio
import io
import logging
import stat

import pytest

from eap_iam_zitadel.bootstrap import amain

from .fakes import FakeZitadel, machine_key_json

ARGS = ["--issuer", "https://auth.example.test", "--tenant", "studio"]
APP = "Durable Bot API"


def run_cli(fake, *extra):
    out = io.StringIO()
    code = asyncio.run(amain([*ARGS, *extra], env={"EAP_ZITADEL_MACHINE_KEY": machine_key_json()}, out=out, http=fake.client))
    return code, out.getvalue()


def bot(secret_file):
    return ("--bot-app", "--bot-secret-file", str(secret_file))


def bot_app(fake):
    (app,) = [a for found in fake.apps.values() for a in found if a["name"] == APP]
    return app["oidcConfig"]


def apps(fake):
    return [a["name"] for found in fake.apps.values() for a in found]


def test_a_run_without_the_flag_makes_no_bot_app_and_leaves_the_instance_settings_alone():
    fake = FakeZitadel()
    fake.oidc_settings["refreshTokenIdleExpiration"] = "3600s"
    code, text = run_cli(fake)
    assert code == 0 and apps(fake) == ["Durable Studio"] and "bot" not in text.lower()
    assert not [p for _, p in fake.requests if p.startswith("/admin/")]
    assert fake.oidc_settings["refreshTokenIdleExpiration"] == "3600s"


def test_the_bot_app_is_a_confidential_web_client_with_code_flow_refresh_tokens_and_jwt_role_tokens(tmp_path):
    fake = FakeZitadel()
    code, text = run_cli(fake, *bot(tmp_path / "secret"))
    assert code == 0 and f"created application {APP}" in text
    cfg = bot_app(fake)
    assert cfg["appType"] == "OIDC_APP_TYPE_WEB"
    assert cfg["authMethodType"] == "OIDC_AUTH_METHOD_TYPE_BASIC"
    assert cfg["responseTypes"] == ["OIDC_RESPONSE_TYPE_CODE"]
    assert cfg["grantTypes"] == ["OIDC_GRANT_TYPE_AUTHORIZATION_CODE", "OIDC_GRANT_TYPE_REFRESH_TOKEN"]
    assert cfg["accessTokenType"] == "OIDC_TOKEN_TYPE_JWT"
    assert cfg["accessTokenRoleAssertion"] and cfg["idTokenRoleAssertion"] and cfg["idTokenUserinfoAssertion"]
    assert cfg["redirectUris"] == ["https://bot.example-org.ai/auth/callback", "http://127.0.0.1:13100/auth/callback"]
    assert cfg["postLogoutRedirectUris"] == ["https://bot.example-org.ai/", "http://127.0.0.1:13100/"]
    assert cfg["devMode"] is True  # the http loopback redirect
    assert cfg["clientId"] in text


def test_the_bot_and_loopback_hosts_are_configurable(tmp_path):
    fake = FakeZitadel()
    code, _ = run_cli(
        fake, *bot(tmp_path / "secret"), "--bot-url", "https://bot.example.test/", "--bot-loopback-url", "http://127.0.0.1:5173"
    )
    assert code == 0
    assert bot_app(fake)["redirectUris"] == ["https://bot.example.test/auth/callback", "http://127.0.0.1:5173/auth/callback"]
    assert bot_app(fake)["postLogoutRedirectUris"] == ["https://bot.example.test/", "http://127.0.0.1:5173/"]


def test_the_client_secret_goes_to_the_owner_only_file_and_never_to_stdout_or_the_log(tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "secret"
    code, text = run_cli(FakeZitadel(), *bot(path))
    assert code == 0
    secret = path.read_text()
    assert secret.startswith("secret-") and secret == secret.strip()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    streams = capsys.readouterr()
    for seen in (text, caplog.text, streams.out, streams.err):
        assert "secret-" not in seen
    assert str(path) in text and "delete the file" in text.lower()


def test_the_output_names_the_scopes_the_bot_must_ask_for(tmp_path):
    fake = FakeZitadel()
    _, text = run_cli(fake, *bot(tmp_path / "secret"))
    (project,) = fake.projects
    for scope in ("openid", "offline_access", f"urn:zitadel:iam:org:project:id:{project}:aud",
                  "urn:zitadel:iam:org:projects:roles", "urn:zitadel:iam:user:resourceowner"):
        assert scope in text, scope


def test_a_second_run_changes_nothing_issues_no_secret_and_leaves_no_file(tmp_path):
    fake = FakeZitadel()
    run_cli(fake, *bot(tmp_path / "first"))
    before = len(fake.mutations())
    code, text = run_cli(fake, *bot(tmp_path / "second"))
    assert code == 0 and "nothing to change" in text and "--rotate-bot-secret" in text
    assert fake.mutations()[before:] == [] and not (tmp_path / "second").exists()
    assert apps(fake) == ["Durable Studio", APP]


def test_rotating_writes_a_new_secret_to_the_file(tmp_path, capsys):
    fake = FakeZitadel()
    run_cli(fake, *bot(tmp_path / "first"))
    code, text = run_cli(fake, *bot(tmp_path / "second"), "--rotate-bot-secret")
    assert code == 0 and f"rotated the client secret of {APP}" in text
    assert (tmp_path / "second").read_text().startswith("rotated-") and "rotated-" not in text + capsys.readouterr().err


def test_an_existing_file_is_never_overwritten_and_nothing_is_called(tmp_path, capsys):
    fake = FakeZitadel()
    path = tmp_path / "secret"
    path.write_text("keep me")
    code, text = run_cli(fake, *bot(path))
    assert code == 2 and text == "" and path.read_text() == "keep me" and fake.requests == []
    assert str(path) in capsys.readouterr().err


def test_an_unwritable_secret_file_stops_before_any_call(tmp_path, capsys):
    fake = FakeZitadel()
    code, _ = run_cli(fake, *bot(tmp_path / "no-such-dir" / "secret"))
    assert code == 2 and fake.requests == [] and "secret file" in capsys.readouterr().err


def test_a_later_failure_keeps_the_issued_secret_and_says_where_it_is(tmp_path, capsys):
    fake = FakeZitadel()
    path = tmp_path / "secret"
    code, _ = run_cli(fake, *bot(path), "--admin-user", "nobody")  # the admin grant comes after the applications
    assert code == 1 and path.read_text().startswith("secret-")
    err = capsys.readouterr().err
    assert str(path) in err and "secret-" not in err


def test_a_failure_before_a_secret_is_issued_leaves_no_file(tmp_path):
    fake = FakeZitadel()
    fake.down = True
    code, _ = run_cli(fake, *bot(tmp_path / "secret"))
    assert code == 1 and not (tmp_path / "secret").exists()


def test_no_secret_in_zitadels_answer_is_a_failure_that_names_the_way_out(tmp_path, capsys):
    fake = FakeZitadel()
    fake.issue_no_secret = True
    code, _ = run_cli(fake, *bot(tmp_path / "secret"))
    assert code == 1 and "--rotate-bot-secret" in capsys.readouterr().err and not (tmp_path / "secret").exists()


def test_a_drifted_bot_app_is_repaired_without_a_new_secret(tmp_path):
    fake = FakeZitadel()
    run_cli(fake, *bot(tmp_path / "first"))
    cfg = bot_app(fake)
    cfg["redirectUris"] = ["https://old.example.test/cb"]
    cfg["grantTypes"] = ["OIDC_GRANT_TYPE_AUTHORIZATION_CODE"]
    code, text = run_cli(fake, *bot(tmp_path / "second"))
    assert code == 0 and f"updated application {APP}" in text and not (tmp_path / "second").exists()
    assert "OIDC_GRANT_TYPE_REFRESH_TOKEN" in cfg["grantTypes"] and cfg["redirectUris"][0].endswith("/auth/callback")


def test_a_rerun_against_omitted_default_enums_writes_nothing(tmp_path):
    fake = FakeZitadel()
    run_cli(fake, *bot(tmp_path / "first"))
    fake.omit_default_enums = True
    before = len(fake.requests)
    code, text = run_cli(fake, *bot(tmp_path / "second"))
    assert code == 0 and "nothing to change" in text
    assert [m for m in fake.requests[before:] if m[0] == "PUT"] == []


def test_a_run_without_the_flag_keeps_an_existing_bot_app(tmp_path):
    fake = FakeZitadel()
    run_cli(fake, *bot(tmp_path / "secret"))
    before = len(fake.mutations())
    code, text = run_cli(fake)
    assert code == 0 and "bot" not in text.lower() and fake.mutations()[before:] == [] and APP in apps(fake)


# ---- refresh token lifetime (instance OIDC settings) -----------------------------------------------------------------


def test_a_long_enough_refresh_token_lifetime_is_left_alone(tmp_path):
    fake = FakeZitadel()
    fake.oidc_settings.update(refreshTokenIdleExpiration="5184000s")  # 60 days
    run_cli(fake, *bot(tmp_path / "secret"))
    assert fake.oidc_settings["refreshTokenIdleExpiration"] == "5184000s"
    assert ("PUT", "/admin/v1/settings/oidc") not in fake.requests


def test_a_short_idle_lifetime_is_raised_to_30_days_and_the_other_lifetimes_stay(tmp_path):
    fake = FakeZitadel()
    fake.oidc_settings.update(refreshTokenIdleExpiration="86400s")
    code, text = run_cli(fake, *bot(tmp_path / "secret"))
    assert code == 0 and "raised the instance refresh token lifetimes" in text
    assert fake.oidc_settings == {
        "accessTokenLifetime": "43200s", "idTokenLifetime": "43200s",
        "refreshTokenIdleExpiration": "2592000s", "refreshTokenExpiration": "7776000s",
    }


def test_an_absolute_lifetime_below_30_days_is_raised_with_it(tmp_path):
    fake = FakeZitadel()
    fake.oidc_settings.update(refreshTokenIdleExpiration="3600s", refreshTokenExpiration="86400s")
    run_cli(fake, *bot(tmp_path / "secret"))
    assert fake.oidc_settings["refreshTokenIdleExpiration"] == "2592000s"
    assert fake.oidc_settings["refreshTokenExpiration"] == "2592000s"


# ---- dry run and usage -----------------------------------------------------------------------------------------------


def test_the_dry_run_needs_no_secret_file_and_writes_nothing():
    fake = FakeZitadel()
    fake.oidc_settings.update(refreshTokenIdleExpiration="86400s")
    code, text = run_cli(fake, "--bot-app", "--dry-run")
    assert code == 0 and fake.mutations() == []
    assert f"create application {APP}" in text and "raise the instance refresh token lifetimes" in text
    assert "secret-" not in text


def test_the_dry_run_never_creates_the_secret_file(tmp_path):
    code, _ = run_cli(FakeZitadel(), *bot(tmp_path / "secret"), "--dry-run")
    assert code == 0 and not (tmp_path / "secret").exists()


@pytest.mark.parametrize("args, message", [
    (("--bot-app",), "--bot-app needs --bot-secret-file"),
    (("--bot-secret-file", "x"), "need --bot-app"),
    (("--rotate-bot-secret",), "need --bot-app"),
    (("--bot-url", "https://bot.example.test"), "need --bot-app"),
    (("--bot-loopback-url", "http://127.0.0.1:1234"), "need --bot-app"),
    (("--bot-app", "--bot-secret-file", "x", "--bot-url", "http://bot.example.test"), "--bot-url"),
    (("--bot-app", "--bot-secret-file", "x", "--bot-url", "https://bot.example.test/path"), "--bot-url"),
    (("--bot-app", "--bot-secret-file", "x", "--bot-url", "https://*.example.test"), "--bot-url"),
    (("--bot-app", "--bot-secret-file", "x", "--bot-loopback-url", "http://bot.example.test:80"), "--bot-loopback-url"),
    (("--bot-app", "--bot-secret-file", "x", "--bot-loopback-url", "http://127.0.0.1"), "--bot-loopback-url"),
    (("--bot-app", "--bot-secret-file", "x", "--platform-users"), "--bot-app"),
    (("--bot-app", "--bot-secret-file", "x", "--instance-policy"), "--bot-app"),
])
def test_a_bad_bot_option_is_a_usage_error_before_any_call(args, message, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fake = FakeZitadel()
    with pytest.raises(SystemExit) as stop:
        run_cli(fake, *args)
    assert stop.value.code == 2 and message in capsys.readouterr().err and fake.requests == []
    assert list(tmp_path.iterdir()) == []
