"""A publish card binds to the drafts it showed (design: studio-operations-as-cards, gap G1).

When the approval card of a publish is written (`eap.tool_approval_begin`), the waiting event also records
`binding`: `{definition id: hash of its draft}` for what approving the card publishes (the Architect's
`publish_agent` and `publish_workflow` with `publish_agents`, the control tools `agent.publish` and `workflow.publish`).
The approved call hands that binding to the shared publish (`eap_run_store.definitions`, `expected_drafts`), which
compares it with the drafts it finds once it holds the row locks and refuses with `changed_since_approval`, writing
nothing, when any of them changed: the model then asks again, and the person sees the new draft.

A card with no `binding` (written before this existed, or one whose drafts could not be read) approves no publish:
the call answers `changed_since_approval` and the model asks again, so no approval ever publishes a draft nobody saw.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.engine import Engine

from eap_run_store import definitions
from eap_schemas.architect import control_tool_name

# The control tools that publish a draft (`control__agent_publish`), with the kind of definition they take and its argument.
CONTROL_PUBLISH_TOOLS: dict[str, tuple[str, str]] = {
    control_tool_name("agent.publish"): ("agent", "agent_id"),
    control_tool_name("workflow.publish"): ("workflow", "workflow_id"),
}
# The argument the control plane's publish tools take for the hash of the draft the card showed. The platform sets
# it from the card; the catalog does not show it to the model.
APPROVED_DRAFT_ARGUMENT = "approved_draft_hash"


UNBOUND_CARD_MESSAGE = (
    "this approval card did not record the draft it showed, so it cannot approve a publish; call again to ask for a new one"
)


def control_binding(engine: Engine, tenant_id: str, tool_name: str, args: dict[str, Any]) -> dict[str, str] | None:
    """The binding of a `control__*` publish call's card (blocking: read it in the approval's begin step), None for
    any other tool or when the call names no draft."""
    found = CONTROL_PUBLISH_TOOLS.get(tool_name)
    if found is None:
        return None
    kind, argument = found
    try:
        definition_id = str(uuid.UUID(str(args.get(argument))))
    except ValueError:
        return None  # the call is refused when it runs
    with engine.connect() as conn:
        return definitions.draft_binding(conn, tenant_id, kind, definition_id) or None


def approved_binding(event_log: Any, tenant_id: str, run_id: str, tool_call_id: str) -> dict[str, str] | None:
    """The `binding` recorded with the card of this tool call, None when the card has none (recorded before bindings,
    or of a tool that publishes nothing). Blocking."""
    waiting = event_log.get_event(tenant_id, run_id, f"tool:{tool_call_id}:approval:waiting")
    data = waiting.data if waiting is not None and isinstance(waiting.data, dict) else {}
    binding = data.get("binding")
    if isinstance(binding, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in binding.items()):
        return binding
    return None


def approved_originals(event_log: Any, tenant_id: str, run_id: str, tool_call_id: str) -> frozenset[str]:
    """The knowledge bases the person who approved this call was checked for (`kb.originals.move`), as the decision
    records them; none when it records nothing, so such a publish is refused. Blocking."""
    decided = event_log.get_event(tenant_id, run_id, f"tool:{tool_call_id}:approval:decision")
    data = decided.data if decided is not None and isinstance(decided.data, dict) else {}
    named = data.get(definitions.APPROVED_ORIGINALS)
    return frozenset(k for k in named if isinstance(k, str)) if isinstance(named, list) else frozenset()


__all__ = ["approved_originals", "APPROVED_DRAFT_ARGUMENT", "UNBOUND_CARD_MESSAGE", "CONTROL_PUBLISH_TOOLS", "approved_binding", "control_binding"]
