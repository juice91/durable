"""Fakes for unit tests and for running the API suite with every plug-in absent (`EAP_IAM_IGNORE_PLUGINS`).

`FakeIdentityProvider` accepts the dev bearer `Bearer dev:<tenant>:<user>` from any peer; `FakePolicyEngine` allows
everything (or nothing). `register_fakes()` registers them locally as `fake`."""

from __future__ import annotations

import re
from collections.abc import Sequence

from eap_iam.protocols import GROUP_IDENTITY, GROUP_POLICY
from eap_iam.registry import PluginContext, register_local
from eap_iam.types import (
    EXTRA_DEV_BEARER,
    All,
    AuthError,
    Decision,
    IdFilter,
    PolicyUnavailable,
    Principal,
    RequestView,
    ResourceRef,
)
from eap_iam.use_grants import ACCESS_WRITE, UseGrant

_SAFE = re.compile(r"^[A-Za-z0-9_-]+$")


class FakeIdentityProvider:
    """The dev bearer from any peer, with the same format rules and messages as `eap-iam-devloopback`."""

    name = "fake"
    kinds = frozenset({"user"})

    async def authenticate(self, request: RequestView) -> Principal | None:
        header = request.header("authorization")
        if header is None or not header.startswith("Bearer dev:"):
            return None
        parts = header.split(":")
        if len(parts) != 3 or parts[0] != "Bearer dev":
            raise AuthError("Invalid Authorization header format", www_authenticate=False)
        tenant, user = parts[1], parts[2]
        if not tenant.strip():
            raise AuthError("Tenant ID cannot be empty", www_authenticate=False)
        if not user.strip():
            raise AuthError("User ID cannot be empty", www_authenticate=False)
        if not _SAFE.match(tenant):
            raise AuthError("Invalid tenant ID format", www_authenticate=False)
        if not _SAFE.match(user):
            raise AuthError("Invalid user ID format", www_authenticate=False)
        return Principal(
            tenant_id=tenant.strip(), kind="user", subject=user.strip(), provider="fake", extra={EXTRA_DEV_BEARER: True}
        )


class FakePolicyEngine:
    name = "fake"
    transitional = False
    features: frozenset[str] = frozenset()

    def __init__(self, allow: bool = True) -> None:
        self.allow = allow

    async def check(self, principal: Principal, action: str, resource: ResourceRef) -> Decision:
        return Decision(allowed=self.allow, reason="fake:allow" if self.allow else "fake:deny")

    async def check_many(
        self, principal: Principal, action: str, resources: Sequence[ResourceRef]
    ) -> dict[str, Decision]:
        return {str(r.id): await self.check(principal, action, r) for r in resources}

    async def filter_ids(
        self, principal: Principal, action: str, kind: str, candidate_ids: Sequence[str] | None = None
    ) -> IdFilter:
        return All()

    async def register_resource(
        self, resource: ResourceRef, creator: str | None = None, parent: ResourceRef | None = None
    ) -> None:
        return None  # nothing to store

    async def unregister_resource(self, resource: ResourceRef) -> None:
        return None


class FakeGrantEngine(FakePolicyEngine):
    """`FakePolicyEngine` that also keeps agent-bound grants in memory (`features` has `agent_grants`). `unavailable` makes
    `used_by` fail like an engine that cannot answer; `fail_for` does that for the named resource kinds only (a policy
    model that does not know a kind yet)."""

    features = frozenset({"agent_grants"})

    def __init__(self, allow: bool = True) -> None:
        super().__init__(allow)
        self.grants: set[tuple[str, str, str, str]] = set()  # (subject kind, subject id, resource kind, resource id)
        self.writers: set[tuple[str, str, str, str]] = set()  # the memory store grants that include writing
        self.unavailable = False
        self.fail_for: set[str] = set()
        self.asked = 0

    @staticmethod
    def _tuple(grant: UseGrant) -> tuple[str, str, str, str]:
        return (grant.subject.kind, str(grant.subject.id), grant.resource.kind, str(grant.resource.id))

    async def grant_use(self, grant: UseGrant) -> None:
        self.grants.add(self._tuple(grant))
        self.writers.discard(self._tuple(grant))
        if grant.access == ACCESS_WRITE:
            self.writers.add(self._tuple(grant))

    async def revoke_use(self, grant: UseGrant) -> None:
        self.grants.discard(self._tuple(grant))
        self.writers.discard(self._tuple(grant))

    async def may_use(self, grant: UseGrant) -> bool:
        if self.unavailable:
            raise PolicyUnavailable("fake engine unavailable")
        return self._tuple(grant) in (self.writers if grant.access == ACCESS_WRITE else self.grants)

    async def used_by(self, subject: ResourceRef, kind: str, access: str | None = None) -> list[str]:
        self.asked += 1
        if self.unavailable or kind in self.fail_for:
            raise PolicyUnavailable("fake engine unavailable")
        held = self.writers if access == ACCESS_WRITE else self.grants
        return sorted(r for sk, si, rk, r in held if (sk, si, rk) == (subject.kind, str(subject.id), kind))

    async def grantees(self, resource: ResourceRef) -> list[ResourceRef]:
        found = [(sk, si) for sk, si, rk, r in self.grants if (rk, r) == (resource.kind, str(resource.id))]
        return [ResourceRef(k, i, resource.tenant_id) for k, i in sorted(found)]


def register_fakes() -> None:
    register_local(GROUP_IDENTITY, "fake", lambda ctx: FakeIdentityProvider())
    register_local(GROUP_POLICY, "fake", lambda ctx: FakePolicyEngine())


__all__ = ["FakeGrantEngine", "FakeIdentityProvider", "FakePolicyEngine", "PluginContext", "register_fakes"]
