"""A value that holds a mask marker came from a masked read: writing it would replace the real one."""

from __future__ import annotations

import pytest

from eap_secrets.redaction import REDACTED, RUN_READ_REDACTED, mask_in_input, mask_stored_value


@pytest.mark.parametrize("marker", [REDACTED, RUN_READ_REDACTED])
@pytest.mark.parametrize("shape", [
    lambda m: m,
    lambda m: f"Bearer {m} and more",
    lambda m: {"a": [1, {"b": m}]},
    lambda m: {m: "a key"},
    lambda m: '{"password": "%s"}' % m,
])
def test_a_marker_anywhere_in_the_value_is_refused_and_the_field_named(marker, shape):
    message = mask_in_input(shape(marker), "input")
    assert message is not None and message.startswith(f"input contains {marker}")
    assert "leave the field out" in message and "give the real value" in message


def test_what_the_masker_wrote_is_refused():
    assert mask_in_input(mask_stored_value({"password": "not-a-real-password"}), "input") is not None


@pytest.mark.parametrize("value", [None, 3, True, "", "REDACTED", "[redacted]", "secret:billing-token", {"a": ["b", 1.5]}])
def test_any_other_value_is_taken(value):
    assert mask_in_input(value, "input") is None


def test_a_deeply_nested_value_is_walked():
    value: object = REDACTED
    for _ in range(100_000):
        value = [value]
    assert mask_in_input(value, "input") is not None
