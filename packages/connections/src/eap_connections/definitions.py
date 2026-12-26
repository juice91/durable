"""Service definitions: data about an outside service, one YAML file each in ``services/``."""

from __future__ import annotations

from collections.abc import Mapping
from functools import cache
from importlib import resources
from types import MappingProxyType
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from eap_connections.modes import Auth

CUSTOM = "custom"

_CONFIG = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class FieldSpec(BaseModel):
    """One input a connection of the service takes."""

    model_config = _CONFIG

    title: str
    secret: bool = False
    required: bool = True
    pattern: str | None = None
    help: str | None = None


class ProbeRequest(BaseModel):
    """The request that shows a connection works."""

    model_config = _CONFIG

    method: Literal["GET", "HEAD", "POST"]
    path: str


class ServiceDefinition(BaseModel):
    model_config = _CONFIG

    id: str
    title: str
    base_url: str
    own_base_url: bool = False  # True: a connection may give its own (self-hosted)
    allowed_hosts: tuple[str, ...]
    auth: Auth
    fields: dict[str, FieldSpec] = {}
    test: ProbeRequest | None = None


@cache
def definitions() -> Mapping[str, ServiceDefinition]:
    """Every shipped definition by id, read once."""
    found: dict[str, ServiceDefinition] = {}
    for entry in sorted(resources.files("eap_connections").joinpath("services").iterdir(), key=lambda e: e.name):
        if entry.name.endswith(".yaml"):
            definition = ServiceDefinition.model_validate(yaml.safe_load(entry.read_text(encoding="utf-8")))
            found[definition.id] = definition
    return MappingProxyType(found)
