"""One registry of the platform's settings (environment variables).

Each setting is declared once in `eap_schemas.settings.catalog` with its type, default, bounds, readers, tier, whether it
is secret and what it does. `get` reads one; `validate` checks every declared setting a process reads, at startup.
docs/configuration.md and docs/configuration-tuning.md are generated from the declarations
(`scripts/ci/settings.py --write`), and the same script lists the names the code reads that are not declared yet.

Standard library only: the API, the worker and the packages they share all import it."""

from __future__ import annotations

import os
from collections.abc import Mapping

from eap_schemas.settings.catalog import SETTINGS
from eap_schemas.settings.core import (
    KINDS,
    PROCESSES,
    TIERS,
    Setting,
    SettingError,
    SettingsError,
    Value,
    parse,
    rule,
)

_BY_NAME: dict[str, Setting] = {setting.name: setting for setting in SETTINGS}


def names() -> list[str]:
    """Every declared name, in the catalogue's order."""
    return list(_BY_NAME)


def declared(name: str) -> Setting:
    """The declaration of `name`; KeyError when it has none."""
    return _BY_NAME[name]


def default(name: str) -> Value:
    return _BY_NAME[name].default


def get(name: str, env: Mapping[str, str] | None = None) -> Value:
    """The value of a declared setting in `env` (the process environment by default). SettingError for a bad value."""
    return parse(_BY_NAME[name], (os.environ if env is None else env).get(name))


def validate(process: str, env: Mapping[str, str] | None = None) -> None:
    """Parse every declared setting `process` reads; SettingsError naming all that are invalid."""
    env = os.environ if env is None else env
    errors = []
    for setting in SETTINGS:
        if process in setting.processes:
            try:
                parse(setting, env.get(setting.name))
            except SettingError as error:
                errors.append(error)
    if errors:
        raise SettingsError(errors)


__all__ = [
    "KINDS",
    "PROCESSES",
    "SETTINGS",
    "TIERS",
    "Setting",
    "SettingError",
    "SettingsError",
    "Value",
    "declared",
    "default",
    "get",
    "names",
    "parse",
    "rule",
    "validate",
]
