"""The one rule for "does this header or field name carry a credential", and the masking built on it."""

from __future__ import annotations

import json

import pytest

from eap_secrets.redaction import mask_stored_value
from eap_secrets.sensitive import is_sensitive_key

# Every name a consumer of the rule has to cover: recorded tool input headers, run values read back by
# platform tools, knowledge-source configs, and telemetry attributes and log text.
SENSITIVE = [
    "authorization", "Authorization", "AUTHORIZATION", "proxy-authorization", "Proxy-Authorization",
    "cookie", "COOKIE", "set-cookie", "Set-Cookie", "session.cookie",
    "x-api-key", "X-Api-Key", "api-key", "Api-Key", "apikey", "APIKEY", "api_key", "apiKey", "my.api_key",
    "x-goog-api-key", "ocp-apim-subscription-key", "openai_api_key",
    "password", "Password", "x-password", "db.password", "passwd", "pwd", "db_pwd",
    "secret", "client_secret", "client-secret", "clientsecret", "my-Secret-thing", "secrets",
    "token", "x-auth-token", "X-Auth-Token", "x-amz-security-token", "access_token", "access-token",
    "accesstoken", "refresh_token", "refreshtoken", "refreshJwt", "id_token", "idtoken", "auth_token",
    "authtoken", "bearer", "x-bearer", "credential", "credentials", "credential_refs",
    "access_key", "access-key", "aws_access_key_id", "private_key", "private-key", "privatekey",
    "jwt", "accessJwt",
]
ORDINARY = [
    "content-type", "Accept", "user-agent", "x-request-id", "idempotency-key", "x-api-version", "key", "name",
    "url", "did", "fine", "monkey", "passage", "author", "session_id", "max_results", "",
]


@pytest.mark.parametrize("name", SENSITIVE)
def test_a_credential_name_is_sensitive(name):
    assert is_sensitive_key(name)


@pytest.mark.parametrize("name", ORDINARY)
def test_an_ordinary_name_is_not(name):
    assert not is_sensitive_key(name)


MASK = "<M>"


def test_a_stored_json_string_is_parsed_and_masked_and_stays_a_string():
    stored = json.dumps({"user": "ann", "password": "fake-pw", "nested": [{"api_key": 123, "ok": True}]})
    out = mask_stored_value(stored, MASK)
    assert isinstance(out, str)
    assert json.loads(out) == {"user": "ann", "password": MASK, "nested": [{"api_key": MASK, "ok": True}]}


def test_json_text_inside_a_value_is_masked_too():
    out = mask_stored_value({"text": json.dumps({"token": "fake-tok"}), "n": 1}, MASK)
    assert out == {"text": json.dumps({"token": MASK}), "n": 1}


@pytest.mark.parametrize("text", [
    "plain words", "42", '"quoted"', "{not json", '{"a": 1,  "b": "spacing is kept"}', "", "[1, 2]",
])
def test_text_with_nothing_to_mask_is_returned_unchanged(text):
    assert mask_stored_value(text, MASK) == text


@pytest.mark.parametrize("value, expected", [
    ("secret:bluesky-password", MASK),
    ("Bearer secret:api_token.v2", f"Bearer {MASK}"),
    ({"note": ["use secret:abc here"]}, {"note": [f"use {MASK} here"]}),
    (json.dumps({"q": "secret:abc"}), json.dumps({"q": MASK})),
    ("a secret: keep this sentence", "a secret: keep this sentence"),
    ("top-secret:abc", "top-secret:abc"),
])
def test_secret_references_are_masked(value, expected):
    assert mask_stored_value(value, MASK) == expected


def test_token_counts_stay_readable():
    usage = {"input_tokens": 12, "total_tokens": 20, "max_tokens": 4.0}
    assert mask_stored_value(usage, MASK) == usage
    assert mask_stored_value({"input_tokens": "fake", "token": 5}, MASK) == {"input_tokens": MASK, "token": MASK}


def test_other_scalars_and_deep_nesting():
    assert mask_stored_value(None, MASK) is None and mask_stored_value(7, MASK) == 7
    deep = "[" * 100_000 + "]" * 100_000
    assert mask_stored_value(deep, MASK) == MASK  # too deep to inspect: nothing of it is returned
