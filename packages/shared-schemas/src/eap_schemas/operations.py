"""Operation cards: the contract between the platform, Studio and the Bot app (design: "Studio operations as cards").

A Bot with the `operations.propose` tool proposes a change; the platform writes a `Card` from facts it read through
the services (the model supplies only `why`), stores it with a hash, and shows it on the approval item. Approving
sends the hash back: what runs is what the card showed.

    Card             the card as written by the platform
    StoredCard       the card plus `card_hash` (what the proposal store keeps)
    card_hash        SHA-256 of the canonical JSON of the card, without what differs per viewer
    plain_text       the complete plain-text rendering: the approval item's `summary`, so a client that knows no
                     cards still shows the truth
    OperationResult  the minimal result the run reads: status, code, a platform message, ids; never an object or a value

Every string a card holds is bounded, and names and lines are collapsed to one line (no control or bidirectional
characters), so a hostile name cannot add a line to the plain text or fake another field. Renderers draw text only.
No I/O.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from eap_schemas._omit import OmitNoneModel

OPERATIONS_TOOL_ID = "operations.propose"
OPERATIONS_TOOL_PREFIX = "operations__"
FIND_TOOL = "operations__find"
PROPOSE_TOOL = "operations__propose"

MAX_WHY_CHARS = 500
MAX_PROPOSE_ARGS_BYTES = 16 * 1024
MAX_OPEN_PER_CONVERSATION = 3
MAX_PER_RUN = 10
LEASE_SECONDS = 120
MAX_TITLE_CHARS = 200
MAX_NAME_CHARS = 100
MAX_LINE_CHARS = 300
MAX_LINES = 40
MAX_CHANGES = 40
MAX_VALUE_CHARS = 500
MAX_CARD_BYTES = 48 * 1024
# Input fields (phase 2): what an approver supplies when approving. Values are never stored, only these definitions.
MAX_INPUT_FIELDS = 8
MAX_INPUT_VALUE_CHARS = 8192  # a masked value
MAX_TEXT_INPUT_CHARS = 1000  # a typed text value (a field's `max_chars` may lower it)
TIER3_EXPIRY_SECONDS = 3600  # a tier 3 card is decided within an hour (spec 4.4, rule 3)
INPUT_NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_.-]{0,99}$"

MAX_ALLOW_ENTRIES = 50
_ALLOW_ENTRY = re.compile(r"^[a-z_]+(\.[a-z_*]+)$")

Tier = Literal[1, 2, 3]
ProposalStatus = Literal["open", "claimed", "succeeded", "failed", "unknown", "stale", "denied", "refused"]

# What differs per viewer: added when the item is read, never stored with the card and never hashed (decision P7).
VIEWER_GRANT_KEYS = ("can_approve", "message")

_CUT = "…"


class OperationsSpec(OmitNoneModel):
    """An agent spec's `operations` section: which operations a Bot with `operations.propose` may propose. `allow` names
    operations (`run.cancel`) or a family (`agent.*`); with none, the default offer (tiers 1 and 2) stands, and `[]`
    offers nothing. A section with only defaults is the same as none (`AgentSpec` drops it)."""

    allow: tuple[str, ...] | None = Field(default=None, max_length=MAX_ALLOW_ENTRIES)

    @field_validator("allow")
    @classmethod
    def _entries(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        for entry in value:
            if not _ALLOW_ENTRY.fullmatch(entry):
                raise ValueError(f"operations.allow entry {entry!r} must look like 'agent.publish' or 'agent.*'")
        if len(set(value)) != len(value):
            raise ValueError("operations.allow lists an operation twice")
        return value

    def is_default(self) -> bool:
        return self.allow is None


def one_line(value: str, limit: int) -> str:
    """`value` as a single line of at most `limit` characters.

    Every run of whitespace, control and format characters (newlines, tabs, bidirectional overrides, zero-width
    joiners) becomes one space, so a name cannot add a line to the plain text or reorder what is shown."""
    out: list[str] = []
    gap = False
    for ch in value:
        if ch.isspace() or unicodedata.category(ch)[0] in ("C", "Z"):
            gap = bool(out)
            continue
        if gap:
            out.append(" ")
            gap = False
        out.append(ch)
    text = "".join(out)
    return text if len(text) <= limit else text[: limit - 1] + _CUT


def _bounded(limit: int):
    def clean(value: Any) -> Any:
        return one_line(value, limit) if isinstance(value, str) else value

    return BeforeValidator(clean)


Name = Annotated[str, _bounded(MAX_NAME_CHARS)]
Line = Annotated[str, _bounded(MAX_LINE_CHARS)]
Lines = Annotated[tuple[Line, ...], Field(max_length=MAX_LINES)]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class InputField(_Frozen):
    """Something the approver supplies at approval time (never the model)."""

    name: str = Field(pattern=INPUT_NAME_PATTERN)
    kind: Literal["secret", "text", "choice", "file", "confirm_name"]
    label: Line
    required: bool = True
    choices: tuple[Line, ...] = Field(default=(), max_length=MAX_LINES)
    max_chars: int | None = Field(default=None, ge=1, le=MAX_INPUT_VALUE_CHARS)  # text: the longest accepted value
    max_bytes: int | None = Field(default=None, ge=1)  # file: the largest accepted file
    accept: tuple[Annotated[str, Field(max_length=MAX_NAME_CHARS)], ...] = Field(default=(), max_length=MAX_LINES)  # file: media types
    source: Literal["secrets"] | None = None  # choice: the names of the tenant's stored secrets the approver may read


class CardTarget(_Frozen):
    kind: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    id: str = Field(max_length=MAX_NAME_CHARS)
    name: Name
    studio_url: str | None = Field(default=None, max_length=MAX_LINE_CHARS)


class CardChange(_Frozen):
    path: Line
    kind: Literal["added", "removed", "changed"]
    before: Any = None
    after: Any = None

    @field_validator("before", "after")
    @classmethod
    def _bound_text(cls, value: Any) -> Any:
        return value[: MAX_VALUE_CHARS - 1] + _CUT if isinstance(value, str) and len(value) > MAX_VALUE_CHARS else value


class RequestedBy(_Frozen):
    agent_id: str = Field(max_length=MAX_NAME_CHARS)
    agent_name: Name
    conversation_id: str | None = Field(default=None, max_length=MAX_NAME_CHARS)
    run_id: str = Field(max_length=MAX_NAME_CHARS)
    subject: Name  # the person or key the run acts for


class Card(_Frozen):
    operation: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    title: Annotated[str, Field(min_length=1, max_length=MAX_TITLE_CHARS)]
    target: CardTarget
    changes: tuple[CardChange, ...] = Field(default=(), max_length=MAX_CHANGES)
    changes_truncated: bool = False
    effects: Lines = ()
    grants: dict[str, Any] | None = None
    widens: Lines = ()
    warnings: Lines = ()
    undo: Line
    inputs: tuple[InputField, ...] = Field(default=(), max_length=MAX_INPUT_FIELDS)
    needs: Lines = ()
    requested_by: RequestedBy
    why: Annotated[str, Field(min_length=1, max_length=MAX_WHY_CHARS)]
    tier: Tier
    expires_at: datetime

    @field_validator("title", "why")
    @classmethod
    def _one_line(cls, value: str, info) -> str:
        # The limit was checked on the text as sent: a title or a reason over it is refused, not cut.
        return one_line(value, MAX_TITLE_CHARS if info.field_name == "title" else MAX_WHY_CHARS)

    @field_validator("expires_at")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("expires_at needs a time zone")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def _unique_inputs(self) -> "Card":
        names = [field.name for field in self.inputs]
        if len(set(names)) != len(names):
            raise ValueError("an input field is listed twice")
        return self

    @model_validator(mode="after")
    def _size(self) -> "Card":
        if len(_canonical(self.model_dump(mode="json", exclude={"card_hash"}))) > MAX_CARD_BYTES:
            raise ValueError("the card is too large")
        return self


class StoredCard(Card):
    """The card as stored: the card and its hash."""

    card_hash: str = Field(min_length=64, max_length=64)


class OperationResult(_Frozen):
    """What the run reads of an operation: no object, no value, no credential."""

    status: Literal["succeeded", "failed", "outcome_unknown", "refused", "pending"]
    code: str | None = Field(default=None, max_length=MAX_NAME_CHARS)
    message: str | None = Field(default=None, max_length=1000)
    ids: dict[str, str | int] = Field(default_factory=dict)


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _hashed_form(card: Card) -> dict[str, Any]:
    data = card.model_dump(mode="json", exclude={"card_hash"})
    grants = data.get("grants")
    if isinstance(grants, dict):
        data["grants"] = {k: v for k, v in grants.items() if k not in VIEWER_GRANT_KEYS}
    return data


def card_hash(card: Card) -> str:
    """SHA-256 (hex) of the canonical JSON of the card without its hash and without what differs per viewer."""
    return hashlib.sha256(_canonical(_hashed_form(card))).hexdigest()


def _grant_lines(grants: dict[str, Any]) -> list[str]:
    lines: list[str] = []

    def walk(prefix: str, value: Any) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():
                if not prefix and key in VIEWER_GRANT_KEYS:
                    continue
                walk(str(key), inner)
        elif isinstance(value, (list, tuple)):
            items = [_item_text(v) for v in value]
            if items:
                lines.append(f"Grants {prefix}: {', '.join(items)}" if prefix else f"Grants: {', '.join(items)}")
        elif value not in (None, False, "", 0):
            lines.append(f"Grants {prefix}: {value}")

    walk("", grants)
    return [one_line(line, MAX_LINE_CHARS) for line in lines]


def _item_text(value: Any) -> str:
    if isinstance(value, dict):
        return " ".join(f"{k}={v}" for k, v in value.items())
    return str(value)


def _change_line(change: CardChange) -> str:
    if change.kind == "added":
        text = f"added {change.path}: {change.after}"
    elif change.kind == "removed":
        text = f"removed {change.path}: {change.before}"
    else:
        text = f"changed {change.path}: {change.before} -> {change.after}"
    return one_line(text, MAX_LINE_CHARS)


def _mib(size: int) -> str:
    value = size / (1024 * 1024)
    return f"{value:.0f}" if value >= 10 or value == int(value) else f"{value:.1f}"


def _input_line(field: InputField) -> str:
    """What the approver must do for one input field, in words (never a value)."""
    if field.kind == "secret":
        return f"Input (masked, never shown to the Bot): {field.label}"
    if field.kind == "choice":
        return f"Pick: {field.label}"
    if field.kind == "confirm_name":
        return f"Type the name to confirm: {field.label}"
    if field.kind == "file":
        kinds = ", ".join(field.accept) or "any type"
        limit = f", up to {_mib(field.max_bytes)} MiB" if field.max_bytes else ""
        return one_line(f"File: {field.label} ({kinds}{limit})", MAX_LINE_CHARS)
    return f"Input: {field.label}"


def plain_text(card: Card) -> str:
    """The complete plain-text rendering of a card: every fact, one per line, the model's reason last and labelled."""
    target = card.target
    lines = [card.title, f"Target: {target.kind} '{target.name}'" + (f" ({target.studio_url})" if target.studio_url else "")]
    lines += [f"Change: {_change_line(c)}" for c in card.changes]
    if card.changes_truncated:
        lines.append("There are more changes than are listed here.")
    lines += [f"Effect: {e}" for e in card.effects]
    lines += _grant_lines(card.grants) if card.grants else []
    lines += [f"Widens: {w}" for w in card.widens]
    lines += [f"Warning: {w}" for w in card.warnings]
    lines.append(f"Undo: {card.undo}")
    if "cannot be undone" in card.undo.lower():
        lines.append("This cannot be undone.")
    lines += [f"Needs: {n}" for n in card.needs]
    lines += [_input_line(i) for i in card.inputs]
    by = card.requested_by
    lines.append(f"Requested by {by.agent_name}, acting for {by.subject}")
    lines.append(f"The Bot says: {card.why}")
    return "\n".join(lines)
