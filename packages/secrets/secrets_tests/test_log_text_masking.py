"""Free log text and command-line flags: the value beside a credential name is masked, the name stays."""

from __future__ import annotations

import pytest

from eap_secrets.sensitive import mask_log_text

M = "<M>"


@pytest.mark.parametrize("line, expected", [
    # assignments
    ("token=abc123 ok", "token=<M> ok"),
    ("API_TOKEN=abc123", "API_TOKEN=<M>"),
    ("login password=hunter2 done", "login password=<M> done"),
    ("Secret=x Key=y plain", "Secret=<M> Key=<M> plain"),
    ('"password": "two words", "n": 1', '"password": <M>, "n": 1'),
    ("API_KEY = 'x y'", "API_KEY = <M>"),
    ("db.passwd: s3 pwd=s4", "db.passwd: <M> pwd=<M>"),
    ("x-goog-api-key: abc, apikey=def", "x-goog-api-key: <M> apikey=<M>"),
    ("credential=abc jwt: eyJx access_key_id=AK", "credential=<M> jwt: <M> access_key_id=<M>"),
    ("url=https://h/p?token=abc", "url=https://h/p?token=<M>"),
    ("a=token=abc", "a=token=<M>"),
    # authorization schemes and cookies
    ("Authorization: Bearer abc.def", "Authorization: Bearer <M>"),
    ("authorization=Basic dXNlcjpwdw==", "authorization=Basic <M>"),
    ("sending bearer abc123 now", "sending bearer <M> now"),
    ("Set-Cookie: a=1; b=2", "Set-Cookie: <M>"),
    # flags
    ("run --api-key abc --verbose", "run --api-key <M> --verbose"),
    ("run --password 'a b' --x 1", "run --password <M> --x 1"),
    ("run --client-secret=abc", "run --client-secret=<M>"),
    ("run --credential abc --jwt def", "run --credential <M> --jwt <M>"),
    # nothing to hide
    ("plain line with a token mentioned", "plain line with a token mentioned"),
    ("max_tokens=100 input_tokens: 12", "max_tokens=100 input_tokens: 12"),
    ("status: ok --port 80 url=https://h/p", "status: ok --port 80 url=https://h/p"),
    ("password=\nnext line", "password=\nnext line"),
])
def test_log_text(line, expected):
    assert mask_log_text(line, M) == expected


def test_many_lines_and_a_long_run_without_a_separator():
    assert mask_log_text("a\ntoken=x\nb\n", M) == "a\ntoken=<M>\nb\n"
    long = "x" * 200_000
    assert mask_log_text(long, M) == long
