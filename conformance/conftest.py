"""Pytest entry point of the conformance suite: the plugin lives in `conformance_runner.plugin`."""

from conformance_runner.plugin import (  # noqa: F401
    pytest_addhooks,
    pytest_addoption,
    pytest_collect_file,
    pytest_configure,
    pytest_conformance_run_case,
)

pytest_plugins = ["pytester"]
