"""Who a live agent run acts as, and whether it may change anything: the one place `workflows__*` and `operations__*` decide.

The caller is a live agent run (a run token the identity plug-in verified). A run an API key started (itself or through
a run it started) acts with that key's rights as they are now, never its creator's: it reads with `mcp` or `manage` and
changes with `manage`, and the policy engine and allowlists decide the rest. Any other run acts for the person who
started the top of its chain, with their current rights; a run nobody started (a schedule, a webhook, a legacy run) may
read what the policy engine lets it and change nothing; an eval changes nothing. The services a call then uses are built
with the `Access` returned here, so they decide as they would for the person's or the key's own request.
"""

from __future__ import annotations

from dataclasses import dataclass

from eap_iam import Principal, acting_key, key_owner
from eap_run_store import AgentSupervisionStore, ManagingRun

from eap_api.services.access import Access
from eap_api.services.authz import AuthzService
from eap_api.services.errors import Forbidden


@dataclass
class RunCall:
    run: ManagingRun
    tenant: str
    principal: Principal
    access: Access
    tool_call_id: str | None


def managing_run(store: AgentSupervisionStore, caller: Principal, run_id: str) -> ManagingRun:
    run = store.managing_run(caller.tenant_id, run_id)
    if run is None:  # it ended since the identity step
        raise Forbidden("the run is not live", code="run_not_live")
    return run


def run_principal(caller: Principal, run: ManagingRun, write: bool) -> Principal:
    """The principal the services decide for: the identity plug-in's, once the run may do this kind of thing."""
    if write and run.root.run_kind == "eval":
        raise Forbidden("an eval run changes nothing", code="eval_run")
    if acting_key(caller) is not None:
        # The scopes the control plane asks of a key (the engine and the allowlists decide the rest).
        needed = "manage" if write else "mcp"
        if not caller.scopes & ({"manage"} if write else {"mcp", "manage"}):
            raise Forbidden(f"the API key that started this run lacks the {needed} scope", code="scope_required")
    elif write and caller.on_behalf_of is None:
        raise Forbidden("this run was not started by a person or an API key, so it may not change anything", code="no_actor")
    return caller


def resolve_run_call(
    authz: AuthzService, store: AgentSupervisionStore, caller: Principal, run_id: str, tool_call_id: str | None,
    *, write: bool, run: ManagingRun | None = None,
) -> RunCall:
    run = run or managing_run(store, caller, run_id)
    principal = run_principal(caller, run, write)
    access = Access(authz, principal)
    if write and not access.allowed("write", "tenant", None):
        raise Forbidden("the person this run acts for may only read", code="forbidden")
    return RunCall(run, caller.tenant_id, principal, access, tool_call_id)


def acting_user_id(principal: Principal) -> str:
    """Who a change is recorded as made by: the person, or the tenant key."""
    key = acting_key(principal)
    if key is not None and key_owner(principal) is None:
        return f"apikey:{key}"
    return str(principal.on_behalf_of or principal.subject)
