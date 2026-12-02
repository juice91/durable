"""A run is given an input's default only where the schema marks it (`x-eap-apply-default`)."""

from __future__ import annotations

from eap_schemas.workflow_input_defaults import INPUT_DEFAULT_KEY, with_input_defaults

SCHEMA = {"type": "object", "properties": {
    "to": {"type": "string", "default": "a", INPUT_DEFAULT_KEY: True},
    "plain": {"type": "string", "default": "b"},
    "none": {"type": "string", INPUT_DEFAULT_KEY: True},
}}


def test_a_marked_default_fills_what_the_input_leaves_out_and_nothing_else():
    given = {"other": 1}
    assert with_input_defaults(SCHEMA, given) == {"other": 1, "to": "a"}
    assert given == {"other": 1}


def test_a_value_the_input_has_is_kept_even_when_empty():
    assert with_input_defaults(SCHEMA, {"to": ""}) == {"to": ""}


def test_what_is_not_an_object_or_a_schema_is_returned_as_it_is():
    assert with_input_defaults(SCHEMA, "text") == "text"
    assert with_input_defaults(None, {}) == {}
    assert with_input_defaults({"type": "object"}, None) is None
