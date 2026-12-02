"""Secret tags: the labels a tenant puts on a secret's metadata (never on its value)."""

from __future__ import annotations

import pytest

from eap_schemas.secrets import MAX_SECRET_TAGS, SECRET_TAG_MAX_CHARS, is_secret_tag, normalize_secret_tags


@pytest.mark.parametrize("tag", ["prod", "env:prod", "team:data-eng", "owner:ann.b", "v1_2", "9lives", "a" * SECRET_TAG_MAX_CHARS])
def test_a_plain_word_or_key_value_is_a_tag(tag):
    assert is_secret_tag(tag)


@pytest.mark.parametrize(
    "tag",
    ["", "Prod", "env prod", "env:", ":prod", "a:b:c", "-x", "env/prod", "prod\n", "a" * (SECRET_TAG_MAX_CHARS + 1), 7, None],
)
def test_anything_else_is_not(tag):
    assert not is_secret_tag(tag)


def test_normalize_sorts_and_drops_repeats():
    assert normalize_secret_tags(["team:data", "env:prod", "team:data"]) == ["env:prod", "team:data"]
    assert normalize_secret_tags([]) == []


def test_normalize_caps_the_number_of_distinct_tags():
    many = [f"t{i}" for i in range(MAX_SECRET_TAGS)]
    assert len(normalize_secret_tags(many + many)) == MAX_SECRET_TAGS
    with pytest.raises(ValueError, match="at most"):
        normalize_secret_tags([*many, "one-more"])


@pytest.mark.parametrize("bad", ["env:prod", None, {"env": "prod"}, 3])
def test_normalize_needs_a_list(bad):
    with pytest.raises(ValueError, match="list"):
        normalize_secret_tags(bad)


def test_the_refusal_names_the_position_and_never_echoes_the_text():
    """A value pasted into the tags field by mistake must not come back in an error."""
    pasted = "FAKE Pasted Value 0001"
    with pytest.raises(ValueError) as caught:
        normalize_secret_tags(["env:prod", pasted])
    assert "tag 2" in str(caught.value) and "FAKE" not in str(caught.value)
