import pytest

from eap_oauth_server.errors import CATALOGUE, OAuthError


def test_body_is_rfc_6749_json_with_a_fixed_description():
    err = OAuthError("invalid_grant")
    assert err.body == {"error": "invalid_grant", "error_description": CATALOGUE["invalid_grant"]}
    assert err.status == 400


def test_invalid_client_is_401():
    assert OAuthError("invalid_client").status == 401


def test_an_unknown_code_is_a_programming_error():
    with pytest.raises(ValueError):
        OAuthError("made_up")


def test_every_description_is_fixed_text_without_placeholders():
    for text in CATALOGUE.values():
        assert "{" not in text and "%" not in text
