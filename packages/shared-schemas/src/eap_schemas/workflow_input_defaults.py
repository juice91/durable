"""Defaults of a workflow's input that a run applies. Pure.

A JSON Schema `default` only describes an input: a run is not given it. A property that also carries
`"x-eap-apply-default": true` is filled with its default when a run's input leaves it out (a person asks for this when
they import a workflow file whose fixed value became an input)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

INPUT_DEFAULT_KEY = "x-eap-apply-default"


def with_input_defaults(schema: Any, value: Any) -> Any:
    """`value` with every marked default of `schema`'s top-level properties it lacks; anything else as it is."""
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    if not isinstance(properties, Mapping) or not isinstance(value, dict):
        return value
    missing = {
        name: found["default"] for name, found in properties.items()
        if name not in value and isinstance(found, Mapping) and found.get(INPUT_DEFAULT_KEY) is True
        and "default" in found
    }
    return {**value, **missing} if missing else value


__all__ = ["INPUT_DEFAULT_KEY", "with_input_defaults"]
