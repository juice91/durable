"""The three plug-in interfaces. A plug-in distribution registers a factory `create(ctx) -> instance` under the
entry-point group of its interface; core never imports a plug-in."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Protocol, runtime_checkable

from eap_iam.types import (
    AccessRequirement,
    CatalogEntry,
    Decision,
    Grant,
    GrantableRelation,
    IdFilter,
    Member,
    MembershipDeclaration,
    Principal,
    RequestView,
    ResourceRef,
    SessionTokens,
    SignInDeclaration,
    SignInResult,
)

GROUP_IDENTITY = "eap.iam.identity"
GROUP_POLICY = "eap.iam.policy"
GROUP_MEMBERSHIP = "eap.iam.membership"
GROUP_MIGRATIONS = "eap.db.migrations"


@runtime_checkable
class IdentityProvider(Protocol):
    """A provider may also have a `sign_in_declaration` (a `SignInDeclaration`) saying what its sign-ins are; the chain
    puts it on every principal the provider makes. Optional: read it with `sign_in_declaration()`."""

    name: str
    kinds: frozenset[str]  # principal kinds it can produce

    async def authenticate(self, request: RequestView) -> Principal | None:
        """A Principal, or None when this provider does not recognise the request. Raise `AuthError` only when
        the request presents THIS provider's credential and it is invalid: a bad token never falls through."""
        ...


@runtime_checkable
class PasswordSignInProvider(IdentityProvider, Protocol):
    """An identity provider that signs people in with a username and password and issues its own tokens (the built-in
    admin account). The API's sign-in routes call it; the provider does the verification, the throttling and the
    sessions. Every method is synchronous (hashing and a database), refuses with `SignInError`, and never logs a
    password or a token. `client_address` is the caller's address as the entry point established it (for throttling)."""

    def sign_in(self, username: str, password: str, client_address: str) -> SignInResult: ...

    def setup_required(self) -> bool:
        """True while there is no account: the first-run setup is open."""
        ...

    def set_up_admin(self, code: str, username: str, password: str, client_address: str) -> tuple[str, str]:
        """Create the account with the one-time setup code the provider announced: its (tenant id, subject). Refuses
        with `setup_closed` once there is one; of concurrent calls exactly one succeeds."""
        ...

    def change_password(self, username: str, current_password: str, new_password: str, client_address: str) -> SignInResult:
        """Change the password (proven by the current one), end every session and start a new one."""
        ...

    def refresh(self, refresh_token: str) -> SessionTokens:
        """Rotate the refresh token. A spent one ends its session."""
        ...

    def sign_out(self, refresh_token: str) -> tuple[str, str] | None:
        """End the session of the refresh token: its (tenant id, subject), or None when there was none."""
        ...


@runtime_checkable
class PolicyEngine(Protocol):
    name: str
    transitional: bool  # refused in production unless EAP_IAM_ALLOW_TRANSITIONAL=1
    features: frozenset[str]  # "grants", "list_filter", "explain", "contextual_roles"

    async def check(self, principal: Principal, action: str, resource: ResourceRef) -> Decision: ...

    async def check_many(
        self, principal: Principal, action: str, resources: Sequence[ResourceRef]
    ) -> dict[str, Decision]: ...

    async def filter_ids(
        self, principal: Principal, action: str, kind: str, candidate_ids: Sequence[str] | None = None
    ) -> IdFilter: ...

    # Resource lifecycle (design 5.6): called by the service after the commit that creates or deletes a resource. An
    # engine with nothing to store (`openaccess`) does nothing. `creator` is the subject that becomes its owner; a run
    # has no owner and names its `parent` (the agent or workflow it belongs to) instead.
    async def register_resource(
        self, resource: ResourceRef, creator: str | None = None, parent: ResourceRef | None = None
    ) -> None: ...

    async def unregister_resource(self, resource: ResourceRef) -> None: ...


@runtime_checkable
class GrantingPolicyEngine(PolicyEngine, Protocol):
    """A policy engine that stores per-resource grants (features contains "grants"). Studio's Access tab uses it;
    only the relations in `eap_iam.GRANT_RELATIONS` are writable. Raises `GrantError` for a malformed grant and
    `PolicyUnavailable` when the engine cannot answer."""

    async def grant(self, grant: Grant) -> None: ...

    async def revoke(self, grant: Grant) -> None: ...

    async def list_grants(self, resource: ResourceRef) -> list[Grant]: ...

    def grantable(self, kind: str) -> list[GrantableRelation]:
        """The grants a resource of `kind` can hold (empty for a kind with none)."""
        ...


@runtime_checkable
class ExplainingPolicyEngine(PolicyEngine, Protocol):
    """A policy engine that can say what an action needs (features contains "explain")."""

    def requirements(self, action: str, kind: str, has_id: bool) -> AccessRequirement | None:
        """The roles and grants that allow `action` on a `kind` (`has_id` False: the collection), or None when the
        model has no such action. No engine call: it reads the model."""
        ...


@runtime_checkable
class ResourceCatalog(Protocol):
    """Every platform resource with its tenant and creator, read from the platform's own stores (implemented in
    `eap_run_store`, never in a plug-in). A policy plug-in's reconcile job diffs it against its own tuples."""

    def entries(self, tenant_id: str | None = None) -> list[CatalogEntry]: ...


@runtime_checkable
class LinkReconcilingPolicyEngine(PolicyEngine, Protocol):
    """A policy engine that keeps a link per resource, without which the resource is invisible. The worker runs this on a
    schedule so a registration that failed (or a creator that never registered) heals by itself."""

    async def reconcile_links(self, catalog: ResourceCatalog) -> Mapping[str, Mapping[str, int]]:
        """Add the links the catalog implies and the engine lacks. Additive: never removes anything and never adds an
        owner or a grant. Answers what was added, as `{tenant id: {resource kind: count}}`."""
        ...


@runtime_checkable
class MembershipSource(Protocol):
    """A source may also have a `membership_declaration` (a `MembershipDeclaration`): how it reads to people. Optional:
    read it with `membership_declaration()`."""

    name: str
    mutable: bool

    async def roles_of(self, tenant_id: str, subject: str) -> frozenset[str]: ...

    # The member operations behind Studio's Members page (design 7.3). The change is made in the source (the IdP),
    # the single source of truth; a read-only source (`mutable` False) refuses the three writers with
    # `MembershipError("unavailable", ...)`. The last admin can never be demoted or removed (`last_admin`). A source
    # may check that read-then-write: the API calls the three writers under a per-tenant lock shared by its replicas
    # (`eap_api.services.member_lock`), and any other caller must serialise them itself. Its list may also lag behind its
    # writes: the API additionally refuses to rely on an admin it has just taken away (`eap_api.services.members`).
    async def list_members(self, tenant_id: str) -> list[Member]: ...

    async def invite(self, tenant_id: str, email: str, role: str) -> Member: ...

    async def set_role(self, tenant_id: str, member_id: str, role: str) -> Member: ...

    async def remove(self, tenant_id: str, member_id: str) -> None: ...


def sign_in_declaration(provider: object) -> SignInDeclaration:
    """What an identity provider declares; nothing (the safe default) when it declares nothing or something else."""
    declared = getattr(provider, "sign_in_declaration", None)
    return declared if isinstance(declared, SignInDeclaration) else SignInDeclaration()


def membership_declaration(source: object) -> MembershipDeclaration:
    """What a membership source declares, or the empty declaration (also for no source)."""
    declared = getattr(source, "membership_declaration", None)
    return declared if isinstance(declared, MembershipDeclaration) else MembershipDeclaration()


def account_subject_prefixes(providers: Iterable[object]) -> tuple[str, ...]:
    """The subject prefixes of the providers whose people may hold connected accounts."""
    declared = (sign_in_declaration(p) for p in providers)
    return tuple(sorted({d.subject_prefix for d in declared if d.connected_accounts and d.subject_prefix}))
