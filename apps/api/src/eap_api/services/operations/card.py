"""Building a card from an operation's facts (design: "Studio operations as cards", 4.3).

The platform writes the card: the operation says what is true (`Facts`), this module adds who asked, the model's
reason, the tier and the expiry, and keeps every string bounded. Nothing is escaped here: text stays text, and the
renderers draw it as text."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from eap_schemas import settings as platform_settings
from eap_schemas.approvals import DEFAULT_APPROVAL_TIMEOUT_HOURS
from eap_schemas.operations import (
    MAX_CHANGES,
    MAX_INPUT_FIELDS,
    MAX_NAME_CHARS,
    MAX_TITLE_CHARS,
    TIER3_EXPIRY_SECONDS,
    Card,
    CardChange,
    CardTarget,
    RequestedBy,
    one_line,
)

from eap_api.services.masking import mask_value
from eap_api.studio_links import AGENT, KNOWLEDGE_BASE, RUN, WORKFLOW, StudioRef, canonical_path
from eap_api.version_diff import normalize_spec, spec_changes

from eap_api.services.operations.registry import Operation, OperationContext

_STUDIO_KINDS = {"agent": AGENT, "workflow": WORKFLOW, "run": RUN, "knowledge_base": KNOWLEDGE_BASE}


def bounded_name(name: str) -> str:
    """A name from the database as one bounded line, for a title or a fact (the text itself is kept)."""
    return one_line(name, MAX_NAME_CHARS)


def studio_target(kind: str, resource_id: str, name: str) -> CardTarget:
    """The card's target, with a link into Studio where Studio has a page for it (`EAP_STUDIO_URL` makes it absolute)."""
    studio = _STUDIO_KINDS.get(kind)
    url = None
    if studio is not None:
        base = (platform_settings.get("EAP_STUDIO_URL") or "").rstrip("/")
        url = f"{base}{canonical_path(StudioRef(studio, resource_id))}"
    return CardTarget(kind=kind, id=resource_id, name=name, studio_url=url)


def _masked(path: str, value: Any) -> Any:
    """`value` as it may be shown: masked by the name it sits under (a credential's name), then cleared of anything that
    looks like a credential."""
    leaf = path.rsplit(".", 1)[-1].split("[", 1)[0] or "value"
    return mask_value({leaf: value})[leaf]


def masked_value(path: str, value: Any) -> Any:
    """`value` of the field at `path` as a card may show it (masked by the name it sits under)."""
    return _masked(path, value)


def spec_changes_for_card(before: Mapping[str, Any] | None, after: Mapping[str, Any]) -> tuple[tuple[CardChange, ...], bool]:
    """The field-level changes from `before` to `after` (an agent spec), masked, at most `MAX_CHANGES`; True when cut."""
    raw = spec_changes(normalize_spec(dict(before or {})), normalize_spec(dict(after)))
    changes = tuple(
        CardChange(path=c["path"], kind=c["kind"], before=_masked(c["path"], c.get("before")), after=_masked(c["path"], c.get("after")))
        for c in raw[:MAX_CHANGES]
    )
    return changes, len(raw) > MAX_CHANGES


def build_card(
    op: Operation, ctx: OperationContext, args: Any, *, requested_by: RequestedBy, why: str, now: datetime,
    timeout_hours: int = DEFAULT_APPROVAL_TIMEOUT_HOURS,
) -> Card:
    """The card for `op` with `args`: its facts, who asked and why, the tier (the operation's, or higher) and the
    expiry (the approval deadline: `timeout_hours` from `now`, and at most an hour for tier 3: rule 3). The input
    fields are the operation's own and those `describe` adds for this card."""
    facts = op.describe(ctx, args)
    tier = max(op.tier, facts.tier or op.tier)
    seconds = timeout_hours * 3600
    if tier == 3:
        seconds = min(seconds, TIER3_EXPIRY_SECONDS)
    inputs = tuple(op.inputs) + tuple(facts.inputs)
    if len(inputs) > MAX_INPUT_FIELDS:
        raise ValueError(f"a card has at most {MAX_INPUT_FIELDS} input fields")
    if len({field.name for field in inputs}) != len(inputs):
        raise ValueError("an input field is listed twice")
    return Card(
        operation=op.id,
        title=one_line(facts.title, MAX_TITLE_CHARS),
        target=facts.target,
        changes=facts.changes,
        changes_truncated=facts.changes_truncated,
        effects=facts.effects,
        grants=facts.grants,
        widens=facts.widens,
        warnings=facts.warnings,
        undo=facts.undo,
        inputs=inputs,
        needs=facts.needs,
        requested_by=requested_by,
        why=why,
        tier=tier,
        expires_at=now + timedelta(seconds=seconds),
    )
