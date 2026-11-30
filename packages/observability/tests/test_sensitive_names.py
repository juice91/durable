"""Telemetry builds its credential-key patterns from the platform's one list of sensitive names."""

from __future__ import annotations

import pytest

from eap_observability.redaction import redact, redact_attribute
from eap_secrets.sensitive import SENSITIVE_NAMES, is_sensitive_key

NAMES = [
    "authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "api-key", "api_key", "apikey",
    "password", "passwd", "pwd", "secret", "client_secret", "clientsecret", "token", "access_token", "accesstoken",
    "refresh_token", "id_token", "auth_token", "bearer", "credential", "credentials", "access_key", "private_key",
    "private-key", "jwt",
]


@pytest.mark.parametrize("name", NAMES)
def test_attributes_and_log_text_cover_the_name(name):
    assert is_sensitive_key(name)
    assert redact_attribute(f"app.{name}", "fake-value-123") == "[REDACTED]"
    assert "fake-value-123" not in redact(f"call failed {name}=fake-value-123 done")


def test_every_shared_entry_is_covered_by_telemetry():
    for pattern in SENSITIVE_NAMES:
        example = pattern.replace("[_.-]?", "_").replace("[_-]?", "_").rstrip("?")
        assert redact_attribute(example, "x") == "[REDACTED]", pattern


def test_token_counts_are_not_credentials_in_telemetry():
    assert redact_attribute("gen_ai.usage.input_tokens", 12) == 12
