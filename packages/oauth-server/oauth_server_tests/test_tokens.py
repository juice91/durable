import re

from eap_oauth_server import tokens

URL_SAFE = re.compile(r"^[A-Za-z0-9_-]+$")


def test_secret_shape_and_uniqueness():
    first, second = tokens.new_secret(), tokens.new_secret()
    assert len(first) == 43 and URL_SAFE.match(first)
    assert first != second


def test_access_and_refresh_tokens_carry_their_prefix():
    access, refresh = tokens.new_access_token(), tokens.new_refresh_token()
    assert access.startswith("eat_") and len(access) == 47
    assert refresh.startswith("ert_") and len(refresh) == 47


def test_sha256_hex_is_the_standard_digest():
    assert tokens.sha256_hex("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_looks_like_access_token():
    assert tokens.looks_like_access_token("eat_" + "A" * 43) is True
    assert tokens.looks_like_access_token("pos_" + "A" * 43) is False
    assert tokens.looks_like_access_token("ert_" + "A" * 43) is False
    assert tokens.looks_like_access_token("eat_" + "A" * 42) is False
    assert tokens.looks_like_access_token("eat_" + "A" * 42 + "!") is False


def test_refresh_token_shape():
    assert tokens.looks_like_refresh_token("ert_" + "A" * 43) is True
    assert tokens.looks_like_refresh_token("eat_" + "A" * 43) is False
