"""The `bot` section of an agent spec (docs/agents/supervision.md): what marks an agent as a Bot.

The section's presence is the mark, so an empty one (`{}`) counts; an agent without it keeps its exact JSON and
`canonical_spec_hash`. What it holds is for the people and apps that list Bots: nothing in the platform acts on it."""

from __future__ import annotations

from typing import Any

import regex
from pydantic import Field, field_validator

from eap_schemas._omit import OmitNoneModel

MAX_TEMPLATE_ID_CHARS = 64
MAX_ICON_GRAPHEMES = 8
# A grapheme may stack any number of combining marks; the longest emoji sequences are about a dozen code points each.
MAX_ICON_CHARS = 128
MAX_BOT_SUMMARY_CHARS = 200
_TEMPLATE_ID = regex.compile(r"[a-z0-9-]+")


class BotSpec(OmitNoneModel):
    """Every field is optional; a blank one is the same as none."""

    template_id: str | None = Field(default=None, max_length=MAX_TEMPLATE_ID_CHARS)
    icon: str | None = Field(default=None, max_length=MAX_ICON_CHARS)
    summary: str | None = Field(default=None, max_length=MAX_BOT_SUMMARY_CHARS)

    @field_validator("icon", "summary", mode="before")
    @classmethod
    def _trim(cls, value: Any) -> Any:
        return (value.strip() or None) if isinstance(value, str) else value

    @field_validator("template_id", mode="before")
    @classmethod
    def _blank(cls, value: Any) -> Any:
        return None if value == "" else value

    @field_validator("template_id")
    @classmethod
    def _template_id(cls, value: str | None) -> str | None:
        if value is not None and not _TEMPLATE_ID.fullmatch(value):
            raise ValueError("template_id may use only a-z, 0-9 and -")
        return value

    @field_validator("icon")
    @classmethod
    def _icon(cls, value: str | None) -> str | None:
        if value is not None and len(regex.findall(r"\X", value)) > MAX_ICON_GRAPHEMES:
            raise ValueError(f"icon may be at most {MAX_ICON_GRAPHEMES} characters, such as one emoji")
        return value


__all__ = [
    "BotSpec", "MAX_BOT_SUMMARY_CHARS", "MAX_ICON_CHARS", "MAX_ICON_GRAPHEMES", "MAX_TEMPLATE_ID_CHARS",
]
