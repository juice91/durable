"""Constraints carried by a principal, evaluated before the policy engine is asked (design 1.5, 2.3).

The mapping from action to required scope is data here, not code in a plug-in."""

from __future__ import annotations

from eap_iam.types import (
    ACTION_INGEST_OTLP,
    ACTION_MCP_MANAGE,
    ACTION_MCP_READ,
    ACTION_RUN_AGUI,
    ACTION_RUN_EXTERNAL,
    ROLE_ADMIN,
    ROLE_EDITOR,
    ROLE_VIEWER,
    Principal,
    ResourceRef,
)

# Scopes that satisfy an action; any one of them is enough, the first is the one named in a refusal.
ACTION_SCOPES: dict[str, tuple[str, ...]] = {
    ACTION_RUN_AGUI: ("agui:run",),
    ACTION_INGEST_OTLP: ("otlp",),
    ACTION_MCP_READ: ("mcp", "manage"),
    ACTION_MCP_MANAGE: ("manage",),
    ACTION_RUN_EXTERNAL: ("run",),
}


# The scopes a personal API key may carry, by the role of its owner (the union over the owner's roles). A viewer reads
# only (`mcp` is the read scope of the MCP control endpoint); `agui:run` starts runs, `manage` and `otlp` write;
# `publish` and `approvals:own` are named on purpose (eap_iam.keys). `otlp` stays with admins: it feeds the tenant's telemetry store. No role holds `run`: it belongs to an external client
# (a key an admin makes for it), never to a person.
ROLE_SCOPES: dict[str, frozenset[str]] = {
    ROLE_ADMIN: frozenset({"agui:run", "mcp", "manage", "otlp", "publish", "approvals:own"}),
    ROLE_EDITOR: frozenset({"agui:run", "mcp", "manage", "publish", "approvals:own"}),
    ROLE_VIEWER: frozenset({"mcp"}),
}


def scopes_for_roles(roles: "frozenset[str] | set[str] | tuple[str, ...]") -> frozenset[str]:
    """The scopes a key owned by someone with `roles` may carry; an unknown role grants none."""
    allowed: frozenset[str] = frozenset()
    for role in roles:
        allowed |= ROLE_SCOPES.get(role, frozenset())
    return allowed


def has_required_scope(principal: Principal, action: str) -> bool:
    """True when `action` needs no scope, or the principal carries one that satisfies it."""
    needed = ACTION_SCOPES.get(action)
    return needed is None or any(scope in principal.scopes for scope in needed)


# The allowlist of a principal that names the resources of each kind a key can be limited to.
ALLOWLISTS: dict[str, str] = {"agent": "agent_ids", "workflow": "workflow_ids", "memory_store": "memory_store_ids"}


def allowlist(principal: Principal, kind: str) -> tuple[str, ...] | None:
    """The ids of `kind` the principal's allowlists let it reach; None: no restriction. Fail closed: a NULL list allows
    everything only when every list is NULL."""
    name = ALLOWLISTS.get(kind)
    if name is None or all(getattr(principal, other) is None for other in ALLOWLISTS.values()):
        return None
    return getattr(principal, name) or ()


def permits(principal: Principal, action: str, resource: ResourceRef | None = None) -> bool:
    """The pure constraint check: the scope the action needs, then the agent / workflow / memory store allowlists.

    Only API-key principals and the runs a key started carry constraints; every other kind passes here and is decided
    by the policy engine."""
    if principal.kind != "api_key" and not (principal.kind == "run" and principal.extra.get("key_id")):
        return True
    if not has_required_scope(principal, action):
        return False
    if resource is None:
        return True
    listed = allowlist(principal, resource.kind)
    return listed is None or (resource.id is not None and str(resource.id) in listed)
