"""The approval card of a chat product (MCP Apps): `approvals.show` and the page that draws what it returns.

The page (`approval_card.html`) is static, the same for everyone and holds no tenant data; its buttons call
`approvals.decide`. It has no rule about approvals: `card_item` says whether there is an Approve button, and
`ApprovalService` decides every approval. A client without MCP Apps gets the same result as text."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.apps import UI_MIME_TYPE, AppConfig

from eap_api.mcp_control.helpers import approvals, tenant_run, uid, with_studio_url
from eap_api.mcp_control.routing import call_service
from eap_api.services.approvals import TIER3_CALLS

PAGE = Path(__file__).with_name("approval_card.html").read_text(encoding="utf-8")
# The address changes with the content, so a product that keeps pages by address gets a new one.
PAGE_URI = f"ui://approvals/card-{hashlib.sha256(PAGE.encode('utf-8')).hexdigest()[:8]}.html"


def card_item(item: dict[str, Any]) -> dict[str, Any]:
    """One inbox item as the card draws it. `can_approve` only says whether the card has an Approve button: it is false
    when this connection cannot approve (`grants`, tier 3) and when the person has to type something."""
    card = item.get("card") or {}
    grants = item.get("grants") or card.get("grants") or {}
    text = item.get("summary") or item.get("prompt") or item.get("tool_name")
    if grants.get("message"):
        text = f"{text}\n{grants['message']}"
    needs_studio = (
        grants.get("can_approve") is False
        or card.get("tier") == 3
        or str(item.get("tool_name") or "").replace("__", ".") in TIER3_CALLS
        or card.get("inputs")
        or item.get("secret")
        or "asked_by" in item  # a child run's question: the answer is typed, also when its context cannot be read
        or item.get("resume_schema")
    )
    return {
        "run_id": item["run_id"],
        "kind": item["kind"],
        "key": item["approval_key"],
        "text": text,
        "can_approve": not needs_studio,
        "card_hash": item.get("card_hash"),
        "studio_url": with_studio_url(item)["studio_url"],
    }


def register(mcp: FastMCP, tool: Any) -> None:
    from eap_api.mcp_control.server import current_ctx

    @mcp.resource(PAGE_URI, mime_type=UI_MIME_TYPE, tags={"architect"})
    def approval_card_page() -> str:
        return PAGE

    @tool("approvals.show", human_only=True, app=AppConfig(resource_uri=PAGE_URI))
    async def approvals_show(run_id: str) -> dict[str, Any]:
        """Show the person a card with Approve and Deny buttons for what a run waits for: {items}, each with its
        `studio_url`. Call it after agent.chat returned `pending_approvals`, or when the person asks for the cards of a
        run. An approval the person types instead still goes through approvals.decide."""
        ctx = current_ctx()
        await tenant_run(ctx, run_id)
        listed = await call_service(
            ctx, approvals(ctx), lambda s: s.list(
                ctx.tenant_id, status="pending", run_id=str(uid(run_id, "run_id")), limit=100, masked=True),
        )
        return {"items": [card_item(item) for item in listed["items"]]}
