"""The `bot` section of an agent spec: what marks an agent as a Bot (docs/agents/supervision.md)."""

from __future__ import annotations

import hashlib
import json

import pytest
from pydantic import ValidationError

from eap_schemas import AgentSpec, canonical_spec_hash

BASE = {"name": "Bot", "instructions": "Watch.", "model": {"provider": "test", "name": "echo"}}
# One grapheme made of seven code points (a family joined with zero-width joiners).
FAMILY = "\U0001f468‍\U0001f469‍\U0001f467‍\U0001f466"
FLAG = "\U0001f1f9\U0001f1fc"  # one grapheme, two code points


def spec(**extra):
    return AgentSpec.model_validate({**BASE, **extra})


@pytest.mark.parametrize("extra", [{}, {"bot": None}])
def test_a_spec_without_a_bot_section_keeps_its_json_and_hash(extra):
    parsed = spec(**extra)
    dumped = parsed.model_dump(mode="json")
    assert parsed.bot is None
    assert "bot" not in dumped
    # The hash of this spec as stored before the section existed.
    stored = json.dumps(dumped, sort_keys=True, separators=(",", ":"))
    assert canonical_spec_hash(parsed) == hashlib.sha256(stored.encode()).hexdigest()
    assert canonical_spec_hash(parsed) == canonical_spec_hash(spec())


def test_an_empty_section_marks_a_bot_and_is_kept():
    parsed = spec(bot={})
    assert parsed.bot is not None
    assert parsed.model_dump(mode="json")["bot"] == {}
    assert AgentSpec.model_validate(parsed.model_dump(mode="json")) == parsed
    assert canonical_spec_hash(parsed) != canonical_spec_hash(spec())


def test_a_full_section_round_trips_and_changes_the_hash():
    section = {"template_id": "daily-news-2", "icon": "\U0001f4f0", "summary": "每天早上整理你指定的新聞來源"}
    parsed = spec(bot=section)
    assert parsed.model_dump(mode="json")["bot"] == section
    assert AgentSpec.model_validate(parsed.model_dump(mode="json")) == parsed
    assert canonical_spec_hash(parsed) != canonical_spec_hash(spec(bot={}))


def test_blank_values_are_left_out_and_text_is_trimmed():
    parsed = spec(bot={"template_id": "", "icon": "  ", "summary": " Reports. "})
    assert parsed.model_dump(mode="json")["bot"] == {"summary": "Reports."}


@pytest.mark.parametrize("section", [
    {"template_id": "a" * 64},
    {"summary": "字" * 200},
    {"icon": FAMILY * 8},  # eight graphemes, far more code points
    {"icon": FLAG * 8},
    {"icon": "ABCDEFGH"},
])
def test_the_limits_are_inclusive(section):
    assert spec(bot=section).model_dump(mode="json")["bot"] == section


@pytest.mark.parametrize("section", [
    {"template_id": "a" * 65},
    {"template_id": "Daily"},
    {"template_id": "daily_news"},
    {"template_id": "daily news"},
    {"template_id": "daily\n"},
    {"summary": "x" * 201},
    {"icon": FAMILY * 9},
    {"icon": FLAG * 9},
    {"icon": "ABCDEFGHI"},
    {"icon": "e" + "́" * 200},  # one grapheme, but no icon is this long
    {"icon": 7},
    {"name": "x"},
])
def test_a_bad_section_is_refused(section):
    with pytest.raises(ValidationError):
        spec(bot=section)


@pytest.mark.parametrize("value", [True, "yes", []])
def test_the_section_is_an_object(value):
    with pytest.raises(ValidationError):
        spec(bot=value)
