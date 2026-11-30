"""`redact` covers values that are not strings: a number (or another scalar) that spells a secret is replaced."""

from __future__ import annotations

import pytest

from eap_secrets.redaction import REDACTED, redact, secret_variants

NUMBER = "90817263544536"


@pytest.mark.parametrize("secret, echoed", [
    (NUMBER, int(NUMBER)),
    (NUMBER, -int(NUMBER)),
    (NUMBER, int("1" + NUMBER)),
    ("4815.1623", 4815.1623),
    (f"Bearer {NUMBER}", int(NUMBER)),
    ("true", True),
    ("null", None),
])
def test_a_scalar_that_spells_a_secret_is_redacted(secret, echoed):
    variants = secret_variants([secret])
    got = redact({"a": [echoed, {"b": echoed}]}, variants)
    assert got == {"a": [REDACTED, {"b": REDACTED}]}


def test_other_scalars_keep_their_type_and_value():
    value = {"n": 12, "f": 1.5, "t": True, "none": None, "big": 10**30}
    got = redact(value, secret_variants([NUMBER]))
    assert got == value and [type(v) for v in got.values()] == [int, float, bool, type(None), int]
