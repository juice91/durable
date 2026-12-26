"""Who may publish a workflow with a `kb.originals.move` step: `edit` on every knowledge base it names, and tenant
admin (docs/knowledge/originals.md). Every publish checks it here with the publisher's rights, and hands the result
to `eap_run_store.definitions`, which refuses a knowledge base it was not handed. `access` None: no caller to check."""

from __future__ import annotations

from typing import Any

from sqlalchemy.engine import Engine

from eap_run_store import KnowledgeStore
from eap_run_store.definitions import ORIGINALS_NOT_ALLOWED, originals_refusal
from eap_run_store.workflow_checks import originals_targets

from eap_api.services.access import Access
from eap_api.services.errors import Forbidden


def _may(access: Access | None, kb_id: str) -> bool:
    return access is None or (
        access.allowed("manage_settings", "tenant", None) and access.allowed("edit", "knowledge_base", kb_id))


def _names(access: Access | None, engine: Engine, tenant_id: str, kb_ids: list[str]) -> str:
    """"knowledge base `name`, ...": the id instead of the name for one the caller may not read."""
    found = {kb["id"]: kb["name"] for kb in KnowledgeStore(engine).get_knowledge_bases(tenant_id, kb_ids)}
    shown = (found[i] if i in found and (access is None or access.allowed("read", "knowledge_base", i)) else i
             for i in kb_ids)
    return ", ".join(f"knowledge base `{name}`" for name in shown)


def allowed_originals(access: Access | None, spec: Any) -> frozenset[str]:
    """The knowledge bases of the spec that the caller may publish a move for."""
    return frozenset(kb for kb in originals_targets(spec) if _may(access, kb))


def require_originals(access: Access | None, engine: Engine, tenant_id: str, spec: Any) -> frozenset[str]:
    """`allowed_originals`, refusing (403) when the spec names an existing knowledge base the caller may not publish a
    move for. An id the tenant has no knowledge base under is left to the publish checks, which say so."""
    targets = originals_targets(spec)
    existing = {kb["id"] for kb in KnowledgeStore(engine).get_knowledge_bases(tenant_id, targets)}
    refused = [kb for kb in targets if kb in existing and not _may(access, kb)]
    if refused:
        raise Forbidden(originals_refusal(_names(access, engine, tenant_id, refused)), code=ORIGINALS_NOT_ALLOWED)
    return frozenset(kb for kb in targets if kb in existing)


def originals_card(
    access: Access | None, engine: Engine, tenant_id: str, specs: list[Any], card: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The publish card's line (`PublishGrants.to_json`), saying which knowledge bases' originals the versions
    move and whether this caller may approve that; `card` unchanged when none does."""
    targets = sorted({kb for spec in specs for kb in originals_targets(spec)})
    if not targets:
        return card
    card = card or {"newly_uses": {"mcp_servers": [], "secrets": []}, "can_approve": True, "dynamic": False,
                    "message": None}
    line = (f"It moves the originals of {_names(access, engine, tenant_id, targets)} to object storage; "
            "approving needs edit on it and tenant admin.")
    return {**card, "message": " ".join(filter(None, (card["message"], line))),
            "can_approve": card["can_approve"] and all(_may(access, kb) for kb in targets)}


__all__ = ["allowed_originals", "originals_card", "require_originals"]
