"""The tenant's members, from ZITADEL user grants on the platform project (design 1.7, 7.3).

The change is made in ZITADEL, the single source of truth: no member table here. A tenant is one ZITADEL organisation
(`EAP_ZITADEL_ORG_TENANT_MAP`); a member is a user of that org holding at least one grant on the project, and the
grant's role keys are the roles. Roles count only from an ACTIVE grant of an ACTIVE user of that organisation: an
inactive grant, a deactivated, locked, suspended, deleted or not yet initialised user, a user of another organisation
and any state this code does not know carry none. Such a member is still listed (without roles), so that an admin can
remove it. The grant search says nothing about users, so their states are read with a user search; when that fails,
nothing is answered. On the operator organisation the machine user may write grants but not create users
(`can_create_users`). Writes need the machine user (`EAP_ZITADEL_MACHINE_KEY`); without it the source is
not `configured` and the capabilities answer does not offer it. The last admin can never be demoted or removed."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from eap_iam import MEMBER_ROLES, ROLE_ADMIN, Member, MembershipDeclaration, MembershipError

from eap_iam_zitadel.management import ManagementClient, ZitadelApiError
from eap_iam_zitadel.settings import ZitadelSettings

log = logging.getLogger(__name__)

EMAIL_PATTERN = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,63}$")
MAX_GRANTS = 1000
USER_SEARCH_BATCH = 500
GRANT_ACTIVE = "USER_GRANT_STATE_ACTIVE"
USER_ACTIVE = "USER_STATE_ACTIVE"
USER_INITIAL = "USER_STATE_INITIAL"  # created, not yet initialised: listed as invited
NOT_CONFIGURED = "ZITADEL membership is not configured (the machine user's key is missing)"
# The machine user's own permissions in an organisation say whether it may create users there. On the operator
# organisation it may not (`platform-members` holds ORG_USER_PERMISSION_EDITOR: see platform_setup).
CREATE_PERMISSION = "user.write"
PERMISSIONS_TTL_SECONDS = 60.0
NO_USER_CREATION = (
    "the platform cannot create users in this organisation: create the user in the ZITADEL console first, then add "
    "them here with the same e-mail address"
)


def _wrap(exc: ZitadelApiError) -> MembershipError:
    if exc.status == 404:
        return MembershipError("not_found", "not found in ZITADEL")
    if exc.status == 409:
        return MembershipError("conflict", exc.message or "conflict in ZITADEL")
    log.warning("ZITADEL management call failed: %s", exc)
    return MembershipError("unavailable", "ZITADEL could not be reached or refused the platform's machine user")


def _roles(grants: list[dict[str, Any]], user_state: str | None) -> tuple[str, ...]:
    """The roles a user's grants carry now: those of the active ones, and none unless the user is active."""
    if user_state != USER_ACTIVE:
        return ()
    roles: list[str] = []
    for grant in grants:
        if grant.get("state") == GRANT_ACTIVE:
            roles.extend(str(r) for r in grant.get("roleKeys", []) if str(r) not in roles)
    return tuple(r for r in MEMBER_ROLES if r in roles) + tuple(r for r in roles if r not in MEMBER_ROLES)


def _status(grants: list[dict[str, Any]], user_state: str | None) -> str:
    if not any(g.get("state") == GRANT_ACTIVE for g in grants):
        return "inactive"
    return {USER_ACTIVE: "active", USER_INITIAL: "invited"}.get(user_state or "", "inactive")


def _email(grant: dict[str, Any]) -> str | None:
    return str(grant["email"]).lower() if grant.get("email") else None


def _member(grants: list[dict[str, Any]], user_state: str | None) -> Member:
    """One member from its grants and its user's state (None: not a user of this organisation)."""
    first = grants[0]
    name = first.get("displayName") or " ".join(p for p in (first.get("firstName"), first.get("lastName")) if p) or None
    return Member(
        id=str(first["userId"]),
        email=_email(first),
        display_name=name,
        roles=_roles(grants, user_state),
        status=_status(grants, user_state),
    )


class ZitadelMembership:
    name = "zitadel"
    membership_declaration = MembershipDeclaration(display_name="ZITADEL", subject_prefix="zitadel:")

    def __init__(
        self, settings: ZitadelSettings | None, client: ManagementClient | None, *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._client = client
        # One writer at a time in this process: the last-admin check is read-then-write. Replicas are serialised by
        # the platform, which holds a per-tenant database lock around every write (`MembershipSource`).
        self._write_lock = asyncio.Lock()
        self._clock = clock
        self._can_create: dict[str, tuple[float, bool]] = {}

    @property
    def configured(self) -> bool:
        return self._settings is not None and self._client is not None

    @property
    def mutable(self) -> bool:
        return self.configured

    def _need(self, tenant_id: str) -> tuple[ZitadelSettings, ManagementClient, str]:
        if self._settings is None or self._client is None:
            raise MembershipError("unavailable", NOT_CONFIGURED)
        org = self._settings.org_for_tenant(tenant_id)
        if org is None:
            raise MembershipError("not_found", "this tenant has no ZITADEL organisation")
        return self._settings, self._client, org

    async def can_create_users(self, tenant_id: str) -> bool:
        """Whether an invitation may create a new user in the tenant's organisation (cached for a minute). True when
        ZITADEL cannot say: the invitation itself then answers."""
        _, client, org = self._need(tenant_id)
        hit = self._can_create.get(org)
        now = self._clock()
        if hit is not None and hit[0] > now:
            return hit[1]
        try:
            answer = await client.request("POST", "/auth/v1/permissions/zitadel/me/_search", org_id=org, json={})
        except ZitadelApiError as exc:
            log.warning("ZITADEL permissions could not be read: %s", exc)
            return True
        allowed = CREATE_PERMISSION in answer.get("result", [])
        self._can_create[org] = (now + PERMISSIONS_TTL_SECONDS, allowed)
        return allowed

    async def _grants(self, tenant_id: str, user_id: str | None = None) -> list[dict[str, Any]]:
        settings, client, org = self._need(tenant_id)
        queries: list[dict[str, Any]] = [{"projectIdQuery": {"projectId": settings.project_id}}]
        if user_id:
            queries.append({"userIdQuery": {"userId": user_id}})
        try:
            answer = await client.request(
                "POST", "/management/v1/users/grants/_search", org_id=org, json={"query": {"limit": MAX_GRANTS}, "queries": queries}
            )
        except ZitadelApiError as exc:
            raise _wrap(exc) from None
        return [g for g in answer.get("result", []) if isinstance(g, dict) and g.get("userId")]

    @staticmethod
    def _group(grants: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        by_user: dict[str, list[dict[str, Any]]] = {}
        for grant in grants:
            by_user.setdefault(str(grant["userId"]), []).append(grant)
        return by_user

    async def _user_states(self, tenant_id: str, user_ids: list[str]) -> dict[str, str]:
        """The state of each of these users that belongs to the tenant's organisation. A user the search does not
        return has none."""
        _, client, org = self._need(tenant_id)
        states: dict[str, str] = {}
        for start in range(0, len(user_ids), USER_SEARCH_BATCH):
            batch = user_ids[start : start + USER_SEARCH_BATCH]
            try:
                answer = await client.request(
                    "POST", "/management/v1/users/_search", org_id=org,
                    json={"query": {"limit": len(batch)}, "queries": [{"inUserIdsQuery": {"userIds": batch}}]},
                )
            except ZitadelApiError as exc:
                log.warning("ZITADEL users could not be read: %s", exc)
                raise MembershipError(
                    "unavailable", "ZITADEL could not be reached or refused the platform's machine user"
                ) from None
            for user in answer.get("result", []):
                if isinstance(user, dict) and user.get("id"):
                    states[str(user["id"])] = str(user.get("state") or "")
        return states

    async def roles_of(self, tenant_id: str, subject: str) -> frozenset[str]:
        """The roles a member carries now, by user id (or `zitadel:<id>`) or e-mail; empty for a stranger and for a
        member whose grants or user are not active."""
        wanted = subject.lower()
        subject = subject.removeprefix("zitadel:")  # a principal subject is zitadel:<user id>
        found = {
            user_id: grants
            for user_id, grants in self._group(await self._grants(tenant_id)).items()
            if user_id == subject or _email(grants[0]) == wanted
        }
        if not found:
            return frozenset()
        states = await self._user_states(tenant_id, list(found))
        for user_id, grants in found.items():  # an e-mail may name a deactivated account beside an active one
            if roles := _roles(grants, states.get(user_id)):
                return frozenset(roles)
        return frozenset()

    async def list_members(self, tenant_id: str) -> list[Member]:
        by_user = self._group(await self._grants(tenant_id))
        states = await self._user_states(tenant_id, list(by_user))
        members = [_member(grants, states.get(user_id)) for user_id, grants in by_user.items()]
        return sorted(members, key=lambda m: ((m.email or m.display_name or m.id).lower(), m.id))

    @staticmethod
    def _check_role(role: str) -> None:
        if role not in MEMBER_ROLES:
            raise MembershipError("invalid", f"role must be one of {', '.join(MEMBER_ROLES)}")

    @staticmethod
    def _admins(by_user: dict[str, list[dict[str, Any]]], states: dict[str, str]) -> set[str]:
        return {uid for uid, grants in by_user.items() if ROLE_ADMIN in _roles(grants, states.get(uid))}

    async def invite(self, tenant_id: str, email: str, role: str) -> Member:
        email = email.strip().lower()
        if not EMAIL_PATTERN.match(email):
            raise MembershipError("invalid", "enter a valid e-mail address")
        self._check_role(role)
        settings, client, org = self._need(tenant_id)
        async with self._write_lock:
            try:
                found = await client.request(
                    "POST",
                    "/management/v1/users/_search",
                    org_id=org,
                    json={"queries": [{"emailQuery": {"emailAddress": email, "method": "TEXT_QUERY_METHOD_EQUALS_IGNORE_CASE"}}]},
                )
                users = [u for u in found.get("result", []) if isinstance(u, dict) and u.get("id")]
                created = False
                state = USER_ACTIVE
                if users:
                    user_id = str(users[0]["id"])
                    state = str(users[0].get("state") or "")
                else:
                    if not await self.can_create_users(tenant_id):
                        raise MembershipError("no_user_creation", NO_USER_CREATION)
                    local = email.split("@", 1)[0]
                    try:
                        made = await client.request(
                            "POST",
                            "/v2/users/human",
                            json={
                                "organization": {"orgId": org},
                                "username": email,
                                "profile": {"givenName": local, "familyName": local},
                                "email": {"email": email, "sendCode": {}},
                            },
                        )
                    except ZitadelApiError as exc:
                        if exc.status == 403:
                            raise MembershipError("no_user_creation", NO_USER_CREATION) from None
                        raise
                    user_id = str(made.get("userId") or "")
                    if not user_id:
                        raise MembershipError("unavailable", "ZITADEL did not return the new user")
                    created = True
                if not created and await self._grants(tenant_id, user_id):
                    raise MembershipError("conflict", f"{email} is already a member")
                await client.request(
                    "POST",
                    f"/management/v1/users/{user_id}/grants",
                    org_id=org,
                    json={"projectId": settings.project_id, "roleKeys": [role]},
                )
            except ZitadelApiError as exc:
                raise _wrap(exc) from None
        if created:
            return Member(id=user_id, email=email, roles=(role,), status="invited")
        grant = {"state": GRANT_ACTIVE, "roleKeys": [role]}
        return Member(id=user_id, email=email, roles=_roles([grant], state), status=_status([grant], state))

    async def _target(self, tenant_id: str, member_id: str) -> tuple[list[dict[str, Any]], set[str], str | None]:
        """The member's grants, who is an admin now, and the member's user state."""
        by_user = self._group(await self._grants(tenant_id))
        if member_id not in by_user:
            raise MembershipError("not_found", "no such member")
        states = await self._user_states(tenant_id, list(by_user))
        return by_user[member_id], self._admins(by_user, states), states.get(member_id)

    async def set_role(self, tenant_id: str, member_id: str, role: str) -> Member:
        self._check_role(role)
        _, client, org = self._need(tenant_id)
        async with self._write_lock:
            grants, admins, state = await self._target(tenant_id, member_id)
            if role != ROLE_ADMIN and admins == {member_id}:
                raise MembershipError("last_admin", "the last admin cannot be demoted; promote someone else first")
            try:
                # One grant per user and project is what ZITADEL allows; the first carries the roles.
                grant = grants[0]
                await client.request(
                    "PUT", f"/management/v1/users/{member_id}/grants/{grant['id']}", org_id=org, json={"roleKeys": [role]}
                )
            except ZitadelApiError as exc:
                raise _wrap(exc) from None
        return _member([{**grants[0], "roleKeys": [role]}], state)  # a role change reactivates nothing

    async def remove(self, tenant_id: str, member_id: str) -> None:
        _, client, org = self._need(tenant_id)
        async with self._write_lock:
            grants, admins, _ = await self._target(tenant_id, member_id)
            if admins == {member_id}:
                raise MembershipError("last_admin", "the last admin cannot be removed; promote someone else first")
            try:
                for grant in grants:
                    await client.request("DELETE", f"/management/v1/users/{member_id}/grants/{grant['id']}", org_id=org)
            except ZitadelApiError as exc:
                raise _wrap(exc) from None
