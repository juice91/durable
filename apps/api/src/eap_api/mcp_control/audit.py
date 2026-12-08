"""One audit record per MCP call: tool, tenant, who (key id or dev user) and outcome. Never arguments or
results: they can carry anything an agent or workflow handles. A read of shared memory adds what was read as ids
and counts (`detail`), never text."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

log = logging.getLogger("eap_api.mcp_control")


def audit_call(
    *, tool: str, tenant_id: str, principal_id: str, outcome: str, code: str | None = None,
    detail: Mapping[str, Any] | None = None, principal: Any = None,
) -> None:
    """`outcome` is ok | error | denied | rate_limited; `code` the stable error code of a non-ok one; `detail` the ids
    and counts a tool named (`Ctx.audit`). A call made through an OAuth grant also records the grant and the client."""
    named = dict(detail or {})
    if principal is not None:
        from eap_api.mcp_control.auth import oauth_ids

        grant_id, client_id = oauth_ids(principal)
        if grant_id is not None:
            named["grant"], named["oauth_client"] = grant_id, client_id
    log.info(
        "mcp_call tool=%s outcome=%s tenant=%s principal=%s%s%s",
        tool, outcome, tenant_id, principal_id, f" code={code}" if code else "",
        "".join(f" {k}={v}" for k, v in named.items()),
        extra={
            "eap.audit": "mcp_call",
            "eap.tool": tool,
            "eap.tenant_id": tenant_id,
            "eap.principal": principal_id,
            "eap.outcome": outcome,
            **({"eap.code": code} if code else {}),
            **{f"eap.{k}": v for k, v in named.items()},
        },
    )
