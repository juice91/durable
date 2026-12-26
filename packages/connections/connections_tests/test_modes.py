"""How each mode attaches a credential. Every value here is obviously fake."""

import pickle
from urllib.parse import quote, quote_plus

import httpx2
import pytest
from pydantic import ValidationError

from eap_connections import (
    MODES,
    STEP_MODES,
    ApiTokenAuth,
    Attached,
    BasicAuth,
    ConnectionConfigError,
    NoAuth,
    attach,
    check_conflict,
    credential_keys,
)


def auth(**fields) -> ApiTokenAuth:
    return ApiTokenAuth.model_validate({"mode": "api_token", **fields})


def refused(code, call, *args, **kwargs):
    with pytest.raises(ConnectionConfigError) as e:
        call(*args, **kwargs)
    assert e.value.code == code
    assert e.value.__context__ is None or e.value.__suppress_context__
    return e.value


def test_the_mode_names():
    assert STEP_MODES == ("none", "api_token", "basic")
    assert MODES == ("none", "api_token", "basic", "oauth2_client_credentials")
    assert [credential_keys(m) for m in STEP_MODES] == [(), ("token",), ("password",)]
    refused("connection_mode_unsupported", credential_keys, "oauth2_client_credentials")


def test_a_token_goes_where_the_mode_says():
    assert attach(auth(), {"token": "k"}).headers == {"Authorization": "Bearer k"}
    assert attach(auth(name="X-API-Key"), {"token": "k"}).headers == {"X-API-Key": "k"}
    assert attach(auth(**{"in": "query", "name": "api_key"}), {"token": "k"}).query == (("api_key", "k"),)
    assert attach(auth(prefix="Token "), {"token": "k"}).headers == {"Authorization": "Token k"}


def test_the_default_prefix_is_for_the_authorization_header_only():
    assert attach(auth(name="authorization"), {"token": "k"}).headers == {"authorization": "Bearer k"}
    assert attach(auth(prefix=""), {"token": "k"}).headers == {"Authorization": "k"}
    assert attach(auth(**{"in": "query"}), {"token": "k"}).query == (("Authorization", "k"),)


def test_basic_is_encoded_and_the_encoded_form_is_masked():
    got = attach(BasicAuth(mode="basic", username="u"), {"password": "p"})
    assert got.headers == {"Authorization": "Basic dTpw"} and {"p", "dTpw"} <= set(got.mask)
    assert attach(BasicAuth(mode="basic"), {"password": "p"}).headers == {"Authorization": "Basic OnA="}


def test_no_auth_attaches_nothing():
    assert attach(NoAuth(mode="none"), {}) == Attached(headers={}, query=(), mask=())


def test_a_token_is_masked_in_the_forms_a_url_gives_it():
    value = "fake key+/=1"
    got = attach(auth(**{"in": "query", "name": "k"}), {"token": value})
    on_the_wire = str(httpx2.URL("https://api.x.com/a", params=list(got.query)))
    assert {value, quote(value, safe=""), quote_plus(value)} <= set(got.mask)
    assert any(form in on_the_wire for form in got.mask)


def test_a_pasted_newline_is_trimmed_and_a_control_character_inside_is_refused():
    assert attach(auth(), {"token": "k\r\n"}).headers == {"Authorization": "Bearer k"}
    assert attach(BasicAuth(mode="basic", username="u"), {"password": "p\n"}).headers == {"Authorization": "Basic dTpw"}
    for value in ("a\nb", "a\rb", "a\tb", "a\x00b", "a\x7fb", "a\x85b", "a\u2028b", "\nab"):
        refused("secret_unreadable", attach, auth(), {"token": value})


def test_a_value_a_header_cannot_carry_is_refused_and_may_still_be_used_elsewhere():
    value = "fake-ключ-9"
    error = refused("secret_unreadable", attach, auth(), {"token": value})
    assert value not in f"{error!r} {error}"
    assert attach(auth(**{"in": "query", "name": "k"}), {"token": value}).query == (("k", value),)
    assert attach(BasicAuth(mode="basic", username="u"), {"password": value}).headers
    for mode in (auth(), auth(**{"in": "query", "name": "k"}), BasicAuth(mode="basic")):
        refused("secret_unreadable", attach, mode, {credential_keys(mode.mode)[0]: "fake\udcff"})


@pytest.mark.parametrize("value", ["k ", " "])
def test_a_header_value_with_a_space_at_its_end_is_refused_before_the_client_can_quote_it(value):
    refused("secret_unreadable", attach, auth(), {"token": value})
    refused("secret_unreadable", attach, auth(name="X-API-Key"), {"token": value})


def test_a_space_in_front_of_a_bare_header_value_is_refused():
    refused("secret_unreadable", attach, auth(name="X-API-Key"), {"token": " k"})


def test_a_missing_credential_is_not_found_unless_it_is_optional():
    refused("secret_not_found", attach, auth(), {})
    refused("secret_not_found", attach, BasicAuth(mode="basic", username="u"), {})
    refused("secret_not_found", attach, auth(), {}, optional={"password"})
    assert attach(auth(), {}, optional={"token"}) == Attached(headers={}, query=(), mask=())
    assert attach(auth(), {"token": "k"}, optional={"token"}).headers == {"Authorization": "Bearer k"}


@pytest.mark.parametrize("value", ["", "\n", "\r\n", "a\nb"])
def test_a_credential_that_is_there_but_broken_never_becomes_an_anonymous_call(value):
    refused("secret_unreadable", attach, auth(), {"token": value})
    refused("secret_unreadable", attach, auth(), {"token": value}, optional={"token"})


def test_a_step_may_not_set_what_the_mode_writes():
    header = attach(auth(), {"token": "k"})
    refused("auth_conflict", check_conflict, header, ["authorization"], [])
    refused("auth_conflict", check_conflict, header, [" AUTHORIZATION "], [])
    query = attach(auth(**{"in": "query", "name": "api_key"}), {"token": "k"})
    refused("auth_conflict", check_conflict, query, [], ["API_KEY"])
    check_conflict(header, ["Accept"], ["authorization"])
    check_conflict(query, ["api_key"], ["q"])


def test_nothing_that_is_printed_shows_the_credential():
    got = attach(auth(**{"in": "query", "name": "k"}), {"token": "fake-secret-9"})
    other = attach(BasicAuth(mode="basic", username="u"), {"password": "fake-secret-9"})
    for shown in (repr(got), str(got), repr(other), str(other), f"{other}"):
        assert "fake-secret-9" not in shown and other.headers["Authorization"] not in shown


@pytest.mark.parametrize("name", ["Host", "content-length", "CONNECTION", "Transfer-Encoding", "a b", "a:b", "", "a\n", "é"])
def test_a_header_name_that_may_not_be_written_is_refused(name):
    with pytest.raises(ValidationError):
        auth(name=name)


@pytest.mark.parametrize("fields", [{"name": "a\nb", "in": "query"}, {"name": "", "in": "query"}, {"prefix": "a\r\nb"}, {"prefix": "é "}])
def test_a_name_or_prefix_that_cannot_be_sent_is_refused(fields):
    with pytest.raises(ValidationError):
        auth(**fields)


@pytest.mark.parametrize("username", ["a:b", "a\nb"])
def test_a_username_basic_cannot_carry_is_refused(username):
    with pytest.raises(ValidationError):
        BasicAuth(mode="basic", username=username)


def test_a_validation_error_repeats_no_input():
    with pytest.raises(ValidationError) as e:
        auth(token="fake-secret-9")
    assert "fake-secret-9" not in str(e.value)


def test_a_config_error_carries_only_its_code_and_fixed_text():
    error = ConnectionConfigError("auth_conflict")
    assert error.code == "auth_conflict" and str(error) and error.args == (str(error),)
    assert isinstance(error, ValueError)


def test_a_config_error_survives_pickling():  # a durable step may store the error it raised
    error = pickle.loads(pickle.dumps(ConnectionConfigError("secret_not_found")))
    assert (error.code, str(error)) == ("secret_not_found", str(ConnectionConfigError("secret_not_found")))
