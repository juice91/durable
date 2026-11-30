"""The short human-facing summary of a tool (Studio's tool lists), and the fallback for tools without one."""

import pytest
from pydantic import ValidationError

from eap_schemas.tools import (
    HIDDEN_TOOL_DECLARATIONS,
    MAX_TOOL_SUMMARY_CHARS,
    TOOL_DECLARATIONS,
    ClockNowInput,
    ToolDeclaration,
    tool_summary,
)


@pytest.mark.parametrize("tool_id", [*TOOL_DECLARATIONS, *HIDDEN_TOOL_DECLARATIONS])
def test_every_builtin_tool_has_a_short_one_line_summary(tool_id: str) -> None:
    summary = {**TOOL_DECLARATIONS, **HIDDEN_TOOL_DECLARATIONS}[tool_id].summary
    assert summary and summary == summary.strip()
    assert len(summary) <= MAX_TOOL_SUMMARY_CHARS == 120
    assert "\n" not in summary and "`" not in summary and "{" not in summary


def test_a_declared_summary_is_bounded() -> None:
    with pytest.raises(ValidationError):
        ToolDeclaration(
            id="a.b", title="A", description="d", summary="x" * 121, side_effect=False,
            external_idempotent=False, input_model=ClockNowInput,
        )


def test_the_summary_is_not_part_of_the_input_schema_or_the_description() -> None:
    declaration = TOOL_DECLARATIONS["clock.sleep"]
    assert "summary" not in declaration.input_json_schema()["properties"]
    assert declaration.description.startswith("Waits 1 to 120 whole seconds")


def test_a_declared_summary_wins_over_the_description() -> None:
    assert tool_summary("A long description. More.", "Short one") == "Short one"


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("Search the docs. Returns ten hits.", "Search the docs."),
        ("Navigate to a URL", "Navigate to a URL"),
        ("\n  Take a screenshot\nof the page. Then more.", "Take a screenshot"),
        ("Wait for a condition, e.g. a selector. Or a time.", "Wait for a condition, e.g. a selector."),
        ("Read version 2.0 files", "Read version 2.0 files"),
        ("搜尋文件。回傳結果。", "搜尋文件。"),
        ("Collapse    runs of\tspace.", "Collapse runs of space."),
        ("", ""),
        (None, ""),
    ],
)
def test_without_a_summary_the_first_sentence_of_the_description_is_used(description, expected) -> None:
    assert tool_summary(description) == expected


def test_a_long_first_sentence_is_cut_at_120_characters_with_an_ellipsis() -> None:
    summary = tool_summary("word " * 60)
    assert len(summary) <= 120 and summary.endswith("word…")
    assert tool_summary("x" * 300) == "x" * 119 + "…"
