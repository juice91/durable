"""One masking rule for a managed MCP server's flags and logs, in the API and in the runtime adapter."""

from __future__ import annotations

from pathlib import Path

import pytest

import eap_mcp_runtime
import eap_secrets
from eap_api.mcp_servers.managed import redact_lines

LINES = [
    "x-goog-api-key: fake-value-1",
    "credential=fake-value-2",
    "run --jwt fake-value-3",
    "Authorization: Basic fake-value-4",
    "db.pwd=fake-value-5",
]


@pytest.mark.parametrize("line", LINES)
def test_the_log_tail_masks_every_credential_name(line):
    (masked,) = redact_lines([line], {})
    assert "fake-value" not in masked and "[redacted]" in masked


def test_the_runtime_adapters_copy_of_the_rule_is_the_same_file():
    """The adapter may import no platform code (import contract), so it carries a copy."""
    ours = Path(eap_secrets.__file__).with_name("sensitive.py").read_text()
    theirs = Path(eap_mcp_runtime.__file__).with_name("sensitive.py").read_text()
    assert ours == theirs
