"""What an API key may do in the policy path (docs/iam.md, "API keys in the policy path").

A policy engine that keeps rights does not skip keys. A tenant key may do exactly the actions its scopes list
(`TENANT_KEY_ACTIONS`); everything else is denied. A personal key is its owner, with the owner's current roles, narrowed
to what its scopes cover. A run a key started is bound the same way, whoever created the key. Allowlists are a further
constraint (`eap_iam.permits`). The transitional `openaccess` engine asks none of this: it allows every principal.

Pure data and functions, so every engine and entry point shares one answer."""

from __future__ import annotations

from collections.abc import Iterable

from eap_iam.constraints import scopes_for_roles
from eap_iam.types import ACTION_INGEST_OTLP, ACTION_RUN_EXTERNAL, Principal

# Deliberately named scopes, never implied by another one and never a default.
PUBLISH_SCOPE = "publish"  # publish, restore and archive agents and workflows
APPROVALS_OWN_SCOPE = "approvals:own"  # decide the approvals of runs the same key started
# The scope of an MCP OAuth grant's backing key (docs/mcp-control.md): design with the built-in Architect, have it start
# published workflows, and decide the cards of the Architect runs its own grant started (not of the workflow runs those
# start), after the person confirms in the chat product. Only the platform mints such a
# key, at consent; the routes that mint `pos_` keys never list it. The tool list that holds it (`mcp_control`) has no
# publish, archive or schedule tool of its own: publish, archive and schedule changes happen only through an approved card.
ARCHITECT_SCOPE = "architect"


def _pairs(kinds: Iterable[str], *actions: str) -> frozenset[tuple[str, str]]:
    return frozenset((action, kind) for action in actions for kind in kinds)


_DEFINITIONS = ("agent", "workflow")
_AUTHORED = ("agent", "workflow", "knowledge_base", "schedule")
_READ = _pairs(("tenant", "agent", "workflow", "schedule", "knowledge_base", "memory_store", "mcp_server", "run"), "read")
_SEE = _pairs(("tenant", "agent", "workflow", "run"), "read")

# (action, resource kind) pairs per scope: everything a tenant key may do.
TENANT_KEY_ACTIONS: dict[str, frozenset[tuple[str, str]]] = {
    "mcp": _READ,
    # `write` on the tenant is the AG-UI attachment upload.
    "agui:run": _SEE | _pairs(_DEFINITIONS, "run") | _pairs(("tenant",), "write"),
    "manage": (
        _READ
        | _pairs(_AUTHORED, "create", "edit")
        | _pairs(("agent", "workflow", "knowledge_base", "schedule", "tenant"), "run")
        | _pairs(("tenant",), "write")
    ),
    PUBLISH_SCOPE: _SEE | _pairs(_DEFINITIONS, "publish", "archive"),
    APPROVALS_OWN_SCOPE: _SEE | _pairs(_DEFINITIONS, "approve"),
    # `approve` decides a card, and approving a publish card is publishing: the service also asks for the card's own right
    # (`publish` or `archive` on the definition, `run` on a schedule's workflow), so those are listed. "Own runs only" is
    # the approvals service's rule (`_require_person`), the same one `approvals:own` has.
    ARCHITECT_SCOPE: (
        _SEE
        | _pairs(_DEFINITIONS, "create", "edit", "approve", "publish", "archive")
        | _pairs(("agent", "workflow"), "run")
        | _pairs(("schedule",), "create", "edit")  # `workflow.schedule.set`, after its card; delete is not listed
    ),
    "otlp": _pairs(("tenant",), ACTION_INGEST_OTLP),
    "run": _pairs(("workflow",), ACTION_RUN_EXTERNAL),
}


def acting_key(principal: Principal) -> str | None:
    """The id of the API key whose rights bound `principal`: a key itself, or a run a key started."""
    if principal.kind == "api_key":
        return principal.subject
    if principal.kind == "run":
        found = principal.extra.get("key_id")
        return None if found is None else str(found)
    return None


def key_owner(principal: Principal) -> str | None:
    """The person a personal key acts for; None for a tenant key."""
    owner = principal.extra.get("owner")
    return None if owner is None else str(owner)


def key_scope_allows(principal: Principal, action: str, kind: str) -> bool:
    """Whether the key's scopes cover `action` on a resource of `kind`. Says nothing about the owner of a personal key
    (the engine asks that separately) or about allowlists."""
    verb = action.removeprefix(f"{kind}.")
    scopes = principal.scopes
    if key_owner(principal) is None:
        return any((verb, kind) in TENANT_KEY_ACTIONS.get(scope, ()) for scope in scopes)
    # A personal key: `manage` covers whatever its owner may do and `mcp` every read, but deciding an approval is
    # never implied.
    if verb == "approve":
        return APPROVALS_OWN_SCOPE in scopes
    if "manage" in scopes or ("mcp" in scopes and verb.startswith("read")):
        return True
    return any((verb, kind) in TENANT_KEY_ACTIONS.get(scope, ()) for scope in scopes)


def owner_principal(principal: Principal) -> Principal:
    """The user a personal key (or its run) acts for, with the roles the identity chain put on the principal."""
    return Principal(
        tenant_id=principal.tenant_id, kind="user", subject=str(principal.extra["owner"]), provider=principal.provider,
        roles=principal.roles,
    )


def key_principal(
    *, tenant_id: str, key_id: str, provider: str, scopes: Iterable[str], agent_ids: tuple[str, ...] | None,
    workflow_ids: tuple[str, ...] | None, owner: str | None = None, roles: Iterable[str] = (),
    memory_store_ids: tuple[str, ...] | None = None,
) -> Principal:
    """The principal of a stored key, for code that holds the record and not the credential. A personal key's scopes
    are narrowed to what its owner's `roles` may carry (roles nobody recorded leave the stored scopes; the engine then
    grants nothing by role)."""
    held = frozenset(roles) if owner is not None else frozenset()
    kept = tuple(scopes)
    if held:
        kept = tuple(s for s in kept if s in scopes_for_roles(held))
    return Principal(
        tenant_id=tenant_id, kind="api_key", subject=key_id, provider=provider, on_behalf_of=owner, roles=held,
        scopes=frozenset(kept), agent_ids=agent_ids, workflow_ids=workflow_ids, memory_store_ids=memory_store_ids,
        extra={} if owner is None else {"owner": owner},
    )
