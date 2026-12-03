"""The Members page behind the membership source (design 7.3): list, invite, change a role, remove.

The change is made in the source (ZITADEL), the single source of truth: this service holds no member data. Every call
is admin only (`tenant.manage_members`, decided by the policy engine; the transitional `openaccess` engine allows
every user). With no membership source configured the whole surface answers 404, the same as an unknown route, so a
client cannot tell a missing plug-in from a missing page. Refusals of the source map to the service errors.

The last admin is never demoted or removed, across replicas and a lagging identity provider. Each of the three writes
holds the tenant's cross-replica lock (`services/member_lock.py`), so no check races another write. The source's own
check reads a member list that can be a minute behind, so a demotion or removal also needs another admin in that list
whom the platform has not taken away in the last minutes (`eap_run_store.member_removals`, recorded before the
write)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Protocol

from eap_iam import (
    ROLE_ADMIN,
    Member,
    MembershipError,
    MembershipSource,
    Principal,
    ResourceRef,
    membership_declaration,
)
from eap_observability.redaction import log_failure

from eap_api.services.authz import AuthzService
from eap_api.services.errors import Conflict, Forbidden, InvalidInput, NotFound, Unavailable
from eap_api.services.member_lock import MemberWriteGate

log = logging.getLogger(__name__)

ACTION_MANAGE_MEMBERS = "manage_members"
# Refusals a source raises before it writes anything: the removal recorded for this call did not happen.
_NOTHING_WRITTEN = frozenset({"last_admin", "not_found", "invalid"})
_ERRORS: dict[str, type[Exception]] = {
    "not_found": NotFound,
    "conflict": Conflict,
    "invalid": InvalidInput,
    "unavailable": Unavailable,
    # The source may grant roles in this organisation but not create users there (ZITADEL's operator organisation).
    "no_user_creation": Conflict,
}


def _view(member: Member) -> dict[str, Any]:
    return member.model_dump()


class AdminRemovals(Protocol):
    def record(self, tenant_id: str, member_id: str) -> bool: ...

    def recent(self, tenant_id: str) -> frozenset[str]: ...

    def discard(self, tenant_id: str, member_id: str) -> None: ...


async def _state(operation: Callable[..., Any], *args: str) -> Any:
    """A call to the record of recent removals; without it no admin is taken away."""
    try:
        return await asyncio.to_thread(operation, *args)
    except Exception as exc:
        log_failure(log, "the record of recent admin removals failed", exc, code="members_state_unavailable")
        raise Unavailable(
            "members cannot be changed right now: recent changes cannot be checked", code="members_state_unavailable"
        ) from None


class MembersService:
    def __init__(
        self, source: MembershipSource | None, authz: AuthzService, gate: MemberWriteGate, removals: AdminRemovals,
        on_removed: Callable[[str, str], Awaitable[None]] | None = None,
    ) -> None:
        self._on_removed = on_removed  # what ends with a membership (connected accounts), after the removal
        self._source = source
        self._authz = authz
        self._gate = gate
        self._removals = removals

    async def _guard(self, principal: Principal) -> MembershipSource:
        if self._source is None or not getattr(self._source, "configured", True):
            raise NotFound("not found")
        await self._authz.require(principal, ACTION_MANAGE_MEMBERS, ResourceRef("tenant", None, principal.tenant_id))
        if principal.kind != "user":
            raise Forbidden("only a person may manage members", code="forbidden")
        return self._source

    @staticmethod
    def _refuse(exc: MembershipError) -> Exception:
        if exc.code == "last_admin":
            return Conflict(exc.detail, code="last_admin")
        return _ERRORS.get(exc.code, Unavailable)(exc.detail, code=exc.code)

    async def list(self, principal: Principal) -> dict[str, Any]:
        source = await self._guard(principal)
        try:
            members = await source.list_members(principal.tenant_id)
        except MembershipError as exc:
            raise self._refuse(exc) from None
        # Optional on a source: one that does not say may create the user an invitation names.
        asks = getattr(source, "can_create_users", None)
        try:
            can_create = bool(await asks(principal.tenant_id)) if asks is not None and source.mutable else bool(source.mutable)
        except MembershipError as exc:
            raise self._refuse(exc) from None
        return {
            "items": [_view(m) for m in members], "mutable": bool(source.mutable), "can_create_users": can_create,
            "subject_prefix": membership_declaration(source).subject_prefix,
        }

    async def invite(self, principal: Principal, email: str, role: str) -> dict[str, Any]:
        source = await self._guard(principal)
        self._require_mutable(source)
        try:
            async with self._gate.hold(principal.tenant_id):
                member = await source.invite(principal.tenant_id, email, role)
                if role == ROLE_ADMIN:
                    await self._admin_again(principal.tenant_id, member.id)
                return _view(member)
        except MembershipError as exc:
            raise self._refuse(exc) from None

    async def set_role(self, principal: Principal, member_id: str, role: str) -> dict[str, Any]:
        source = await self._guard(principal)
        self._require_mutable(source)
        try:
            async with self._gate.hold(principal.tenant_id):
                if role == ROLE_ADMIN:
                    member = await source.set_role(principal.tenant_id, member_id, role)
                    await self._admin_again(principal.tenant_id, member_id)
                else:
                    async with self._taking_admin(source, principal.tenant_id, member_id, "demoted"):
                        member = await source.set_role(principal.tenant_id, member_id, role)
                return _view(member)
        except MembershipError as exc:
            raise self._refuse(exc) from None

    async def remove(self, principal: Principal, member_id: str) -> None:
        source = await self._guard(principal)
        self._require_mutable(source)
        try:
            async with self._gate.hold(principal.tenant_id):
                async with self._taking_admin(source, principal.tenant_id, member_id, "removed"):
                    await source.remove(principal.tenant_id, member_id)
        except MembershipError as exc:
            raise self._refuse(exc) from None
        if self._on_removed is not None:
            try:
                await self._on_removed(principal.tenant_id, member_id)
            except Exception as exc:  # noqa: BLE001 - the member is removed; the hourly sweep ends what is left
                log_failure(log, "ending a removed member's connections failed", exc, code="member_cleanup_failed")

    @asynccontextmanager
    async def _taking_admin(self, source: MembershipSource, tenant_id: str, member_id: str, verb: str) -> AsyncIterator[None]:
        """Around a write after which `member_id` is no admin: another one must be certain to stay. The removal is
        recorded first and stays recorded unless the source says nothing was written (a timeout may have written)."""
        members = await source.list_members(tenant_id)
        gone = await _state(self._removals.recent, tenant_id)
        if not any(
            ROLE_ADMIN in m.roles and m.status != "inactive" and m.id != member_id and m.id not in gone for m in members
        ):
            raise MembershipError(
                "last_admin",
                f"the last admin cannot be {verb}; promote someone else first (a change made in the last few minutes "
                "may not count yet)",
            )
        added = await _state(self._removals.record, tenant_id, member_id)
        try:
            yield
        except MembershipError as exc:
            if added and exc.code in _NOTHING_WRITTEN:
                await self._admin_again(tenant_id, member_id)
            raise

    async def _admin_again(self, tenant_id: str, member_id: str) -> None:
        """Forget a recorded removal. A failure only leaves the check stricter until the entry expires."""
        try:
            await asyncio.to_thread(self._removals.discard, tenant_id, member_id)
        except Exception as exc:
            log_failure(log, "a recorded admin removal was not forgotten", exc, code="members_state_unavailable")

    @staticmethod
    def _require_mutable(source: MembershipSource) -> None:
        if not source.mutable:
            raise Conflict("members are managed in the identity provider", code="read_only")
