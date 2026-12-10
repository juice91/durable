"""What the preflight of a gated call found: the words of its approval card and, when the call could not succeed
anyway, why and what to do about it (`refusal`: `{code, message, fix}`). A call with a refusal raises no card
(eap_worker.capabilities): the model reads the refusal and fixes it instead of a person being asked to approve
something that cannot work."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Preflight:
    summary: str
    refusal: dict[str, str] | None = None
    # A publish card: `{definition id: hash of its draft}` of what approving it publishes, read with the facts the
    # summary words (`eap_run_store.definitions.draft_binding`). The approved call publishes only these drafts.
    binding: dict[str, str] | None = None


_FIX_ARGUMENT = "Pass the argument the reason names and call again."
FIXES = {
    "not_found": "Check the id with the list tools, then call again.",
    "builtin_agent": "The Architect does not change a built-in agent; tell the person.",
    "archived": "It is archived; pick another one, or tell the person it has to be unarchived.",
    "no_draft": "Save a draft first, then call again.",
    "invalid_target": _FIX_ARGUMENT,
    "missing_field": _FIX_ARGUMENT,
}
DEFAULT_FIX = "Fix what the reason names, then call again; if you cannot, tell the person what is needed."


def refused(summary: str, code: str, message: str, fix: str | None = None) -> Preflight:
    return Preflight(summary, {"code": code, "message": message, "fix": fix or FIXES.get(code, DEFAULT_FIX)})


__all__ = ["DEFAULT_FIX", "FIXES", "Preflight", "refused"]
