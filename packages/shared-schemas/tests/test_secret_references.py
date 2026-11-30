"""The one walker over secret references, and a tool's declared reference positions."""

from __future__ import annotations

from eap_schemas.secrets import SecretArguments, secret_names, substitute_refs


def test_references_are_found_at_any_depth_as_whole_strings_or_inside_text():
    value = {"a": "secret:x", "b": [{"c": ("secret:y",)}, "plain", "Bearer secret:z"], "secret:key": 3}
    assert secret_names(value) == ["x", "y"]
    assert secret_names(value, embedded=True) == ["x", "y", "z"]


def test_substitution_reports_each_path_and_keeps_what_is_refused():
    seen = []

    def replace(name, path):
        seen.append((name, path))
        return "" if name == "empty" else ("VALUE" if name == "x" else None)

    value = {"a": ["secret:x", "secret:no"], "b": "secret:empty"}
    assert substitute_refs(value, replace) == {"a": ["VALUE", "secret:no"], "b": ""}
    assert seen == [("x", ("a", 0)), ("no", ("a", 1)), ("empty", ("b",))]


def test_a_declaration_limits_the_positions_and_the_ones_a_model_may_fill_alone():
    args = {"url": "secret:u", "headers": {"A": "Bearer secret:h"}, "body": "secret:b", "note": "Bearer secret:n"}
    where = SecretArguments(only=("headers", "body", "note"), embedded=("headers",), without_approval=("body",))
    assert where.names(args) == ["b", "h"]
    assert where.names_needing_approval(args) == ["h"]
    assert SecretArguments(only=()).names(args) == []
    assert SecretArguments().names(args) == ["b", "u"]
    assert where.substitute(args, lambda name, path: name.upper()) == {
        "url": "secret:u", "headers": {"A": "Bearer H"}, "body": "B", "note": "Bearer secret:n",
    }
