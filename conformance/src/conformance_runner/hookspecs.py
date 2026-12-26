"""Hook specifications of the conformance plugin."""

from __future__ import annotations

import pytest


@pytest.hookspec(firstresult=True)
def pytest_conformance_run_case(case, config):
    """Run one case. The default implementation talks to the build named by `--target`."""
