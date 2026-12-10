"""The `apikey` identity provider.

Order of checks for a key, exactly as the entry points always did: authenticate (unknown, malformed, wrong secret,
revoked, expired: 401 `Invalid API key`), the scope the route's action needs (403), the origin (403), then the throttled
`last_used_at` write. A request whose bearer is neither a key nor a run token is not this provider's: it answers None."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from eap_iam import (
    ACTION_AGENT_OPERATIONS,
    ACTION_AGENT_WORKFLOWS,
    ACTION_SCOPES,
    AuthError,
    Principal,
    RequestView,
    SignInDeclaration,
    has_required_scope,
    key_principal,
    scopes_for_roles,
)
from eap_iam.messages import INVALID_API_KEY_DETAIL, ORIGIN_NOT_ALLOWED_DETAIL
from eap_run_store import TERMINAL_RUN_STATUSES, looks_like_api_key, normalize_origin, starting_key
from eap_run_store.run_tokens import looks_like_run_token, signing_key, verify_run_token
from eap_run_store.supervision import AgentSupervisionStore
from sqlalchemy import text

ARCHITECT_SLUG = "architect"
ARCHITECT_RUN_PREFIX = "architect-run:"
AGENT_RUN_PREFIX = "agent-run:"
PROVIDER_AGENT_RUN_TOKEN = "agent-run-token"
PROVIDER_KEY = "api-key"
PROVIDER_RUN_TOKEN = "architect-run-token"
# How long an owner's roles, as the membership source answered, are reused for their personal keys. A member who is
# removed or demoted keeps their keys working (or keeps the old scopes) for at most this long; revoking a key is
# immediate. Documented in docs/iam.md.
OWNER_ROLES_TTL_SECONDS = 60.0
OWNER_ROLES_CACHE_MAX = 1024
MEMBERSHIP_UNAVAILABLE_DETAIL = "Membership could not be checked; try again"

log = logging.getLogger(__name__)


def _origin_allowed(allowed: tuple[str, ...] | None, origin: str | None) -> bool:
    """A present `Origin` must be in a non-NULL list (both sides normalized); no `Origin` (a server-side caller) passes."""
    if allowed is None or origin is None:
        return True
    try:
        normalized = normalize_origin(origin)
    except ValueError:
        return False
    entries: set[str] = set()
    for entry in allowed:
        try:
            entries.add(normalize_origin(entry))
        except ValueError:
            continue  # an entry that is not an origin matches nothing
    return normalized in entries


class ApiKeyIdentityProvider:
    name = "apikey"
    kinds = frozenset({"api_key", "run"})
    # Machines: a key or a run is never a person, whoever owns it.
    sign_in_declaration = SignInDeclaration(display_name="API key", sign_in_label="API key")

    def __init__(
        self, store: Any, engine: Any, env: Mapping[str, str], membership: Any = None, clock: Any = time.monotonic
    ) -> None:
        self._store = store
        self._engine = engine
        self._env = env
        self._membership = membership if membership is not None and getattr(membership, "configured", True) else None
        self._clock = clock
        self._owner_roles: dict[tuple[str, str], tuple[float, frozenset[str]]] = {}

    async def _roles_of_owner(self, tenant_id: str, subject: str) -> frozenset[str]:
        """The owner's CURRENT roles from the membership source, cached for OWNER_ROLES_TTL_SECONDS. A source that
        fails answers 503 (fail closed): a personal key never works on a guess."""
        key = (tenant_id, subject)
        now = self._clock()
        hit = self._owner_roles.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        try:
            roles = frozenset(await self._membership.roles_of(tenant_id, subject))
        except Exception as exc:  # noqa: BLE001 - any failure of the source is "cannot tell"
            # False positive: only the exception's class name is logged; the words "API key" in the message trip the rule.
            # nosemgrep: python.lang.security.audit.logging.logger-credential-leak.python-logger-credential-disclosure
            log.warning("membership lookup for a personal API key or an Architect run failed: %s", type(exc).__name__)
            raise AuthError(MEMBERSHIP_UNAVAILABLE_DETAIL, 503, www_authenticate=False) from None
        if len(self._owner_roles) >= OWNER_ROLES_CACHE_MAX:
            self._owner_roles = {k: v for k, v in self._owner_roles.items() if v[0] > now}
            if len(self._owner_roles) >= OWNER_ROLES_CACHE_MAX:
                self._owner_roles.clear()
        self._owner_roles[key] = (now + OWNER_ROLES_TTL_SECONDS, roles)
        return roles

    async def authenticate(self, request: RequestView) -> Principal | None:
        authorization = request.header("authorization")
        if authorization is None:
            return None
        scheme, _, credential = authorization.partition(" ")
        credential = credential.strip()
        if scheme.lower() != "bearer":
            return None
        if "run" in request.accepts and looks_like_run_token(credential):
            if request.action == ACTION_AGENT_WORKFLOWS:
                return await self._agent_run_token(credential)
            if request.action == ACTION_AGENT_OPERATIONS:
                return await self._agent_run_token(credential, operations=True)
            return await self._run_token(credential)
        if looks_like_api_key(credential):
            return await self._api_key(request, credential)
        return None

    async def _api_key(self, request: RequestView, credential: str) -> Principal:
        # last_used_at is written only once the scope and origin checks pass, so a copied key that a foreign page
        # keeps using (always 403) does not look recently used.
        record = await asyncio.to_thread(self._store.authenticate, credential, touch=False)
        if record is None:
            raise AuthError(INVALID_API_KEY_DETAIL)
        scopes = tuple(record.scopes)
        roles: frozenset[str] = frozenset()
        extra: dict[str, Any] = {}
        if record.owner_subject is not None:
            # A personal key acts for its owner, with at most what the owner's roles allow right now. The subject
            # stays the key id (conversations, OTLP and the key-active check are keyed by it); `owner` is who audit
            # rows and runs name as the actor.
            if self._membership is not None:
                roles = await self._roles_of_owner(record.tenant_id, record.owner_subject)
                if not roles:  # no longer a member
                    raise AuthError(INVALID_API_KEY_DETAIL)
                allowed = scopes_for_roles(roles)
                scopes = tuple(s for s in scopes if s in allowed)
            extra["owner"] = record.owner_subject
            extra["via_api_key"] = record.prefix
            if record.owner_email:
                extra["email"] = record.owner_email
        extra["scope_order"] = scopes
        principal = Principal(
            tenant_id=record.tenant_id,
            kind="api_key",
            subject=record.id,
            provider=PROVIDER_KEY,
            on_behalf_of=record.owner_subject or record.created_by,
            roles=roles,
            scopes=frozenset(scopes),
            agent_ids=record.agent_ids,
            workflow_ids=record.workflow_ids,
            memory_store_ids=record.memory_store_ids,
            allowed_origins=record.allowed_origins,
            extra=extra,
        )
        action = request.action
        if action is not None and not has_required_scope(principal, action):
            raise AuthError(f"API key lacks the {ACTION_SCOPES[action][0]} scope", 403)
        if not _origin_allowed(record.allowed_origins, request.header("origin")):
            raise AuthError(ORIGIN_NOT_ALLOWED_DETAIL, 403)
        await asyncio.to_thread(self._store.touch_last_used, record.id)
        return principal

    async def _run_token(self, credential: str) -> Principal:
        """A live run of the built-in Architect: a signed, unexpired token AND a run row that still exists in the
        tenant, belongs to the built-in `architect` agent and has not ended. Anything else is a plain 401."""
        run = await asyncio.to_thread(self._architect_run, credential)
        if run is None:
            raise AuthError(INVALID_API_KEY_DETAIL)
        tenant_id, run_id, requested_by, key_id = run
        subject = f"{ARCHITECT_RUN_PREFIX}{run_id}"
        if key_id is not None:
            return await self._key_run(tenant_id, subject, key_id)
        roles = await self._roles_of_person(tenant_id, requested_by)
        return Principal(
            tenant_id=tenant_id,
            kind="run",
            subject=subject,
            provider=PROVIDER_RUN_TOKEN,
            # The person who started the Architect's turn (design 8): the run records its actor when the turn starts, so
            # the token needs no claim for it and cannot be made to name someone else. The policy engine decides for this
            # person; the Architect never has more rights than they do.
            on_behalf_of=requested_by,
            roles=roles,
            scopes=frozenset({"mcp", "manage"}),
        )

    async def _key_run(self, tenant_id: str, subject: str, key_id: str) -> Principal:
        """A run an API key started acts with that key's rights as they are now: its scopes and allowlists, and for a
        personal key its owner's current roles. Never with the rights of whoever created the key. A key that is gone,
        revoked or expired, or whose owner is no longer a member, leaves the run no access."""
        record = await asyncio.to_thread(self._store.get, tenant_id, key_id)
        if record is None or record.revoked_at is not None or (
            record.expires_at is not None and record.expires_at <= datetime.now(timezone.utc)
        ):
            raise AuthError(INVALID_API_KEY_DETAIL)
        owner = record.owner_subject
        roles: frozenset[str] = frozenset()
        if owner is not None and self._membership is not None:
            roles = await self._roles_of_owner(tenant_id, owner)
            if not roles:
                raise AuthError(INVALID_API_KEY_DETAIL)
        key = key_principal(
            tenant_id=tenant_id, key_id=record.id, provider=PROVIDER_RUN_TOKEN, scopes=record.scopes,
            agent_ids=record.agent_ids, workflow_ids=record.workflow_ids, memory_store_ids=record.memory_store_ids,
            owner=owner, roles=roles,
        )
        return key.model_copy(update={"kind": "run", "subject": subject, "extra": {**key.extra, "key_id": record.id}})

    async def _agent_run_token(self, credential: str, *, operations: bool = False) -> Principal:
        """A live run of any agent that has the workflow management capability (or, with `operations`, the
        `operations.propose` capability), for `ACTION_AGENT_WORKFLOWS` (`ACTION_AGENT_OPERATIONS`) only: the
        same signed token, a run of the tenant that has not ended and whose spec lists the capability. A run an API key
        started (itself or through a run it started) acts with that key's rights as they are now (`_key_run`);
        any other acts for the person who started the run at the top of its chain, if a person did. What a run a
        schedule or a webhook started may do is decided by the service."""
        run = await asyncio.to_thread(self._managing_run, credential, operations)
        if run is None:
            raise AuthError(INVALID_API_KEY_DETAIL)
        tenant_id, run_id, found = run
        subject = f"{AGENT_RUN_PREFIX}{run_id}"
        if found.key_id is not None:
            key = await self._key_run(tenant_id, subject, found.key_id)
            return key.model_copy(update={
                "provider": PROVIDER_AGENT_RUN_TOKEN, "extra": {**key.extra, "run_id": run_id},
            })
        root = found.root
        requested_by = _requested_by(root.started_by_kind, root.principal, root.on_behalf_of)
        roles = await self._roles_of_person(tenant_id, requested_by)
        return Principal(
            tenant_id=tenant_id,
            kind="run",
            subject=subject,
            provider=PROVIDER_AGENT_RUN_TOKEN,
            on_behalf_of=requested_by,
            roles=roles,
            extra={"run_id": run_id},
        )

    def _managing_run(self, credential: str, operations: bool = False) -> tuple[str, str, Any] | None:
        token = _verified(credential)
        if token is None:
            return None
        found = AgentSupervisionStore(self._engine).managing_run(token.tenant_id, token.run_id)
        if found is None or not (found.proposes_operations if operations else found.manages_workflows):
            return None
        return token.tenant_id, token.run_id, found

    async def _roles_of_person(self, tenant_id: str, subject: str | None) -> frozenset[str]:
        """The CURRENT roles of the person a run acts for, for a policy engine that takes roles from the principal
        (cached like a key owner's). No person, no membership source or a source that fails: no roles, so such an
        engine grants nothing by role (fail closed); the transitional engine reads none and is unaffected."""
        if subject is None or self._membership is None:
            return frozenset()
        try:
            return await self._roles_of_owner(tenant_id, subject)
        except AuthError:  # already logged
            return frozenset()

    def _architect_run(self, credential: str) -> tuple[str, str, str | None, str | None] | None:
        token = _verified(credential)
        if token is None:
            return None
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT r.status, a.slug, a.builtin, r.started_by_kind, r.principal, r.on_behalf_of, r.started_by_key "
                    "FROM runs r JOIN agents a ON a.id = r.agent_id "
                    "WHERE r.id = :r AND r.tenant_id = :t"
                ),
                {"r": token.run_id, "t": token.tenant_id},
            ).first()
        if row is None or row[0] in TERMINAL_RUN_STATUSES or not row[2] or row[1] != ARCHITECT_SLUG:
            return None
        key_id = starting_key(row[6], row[3], row[4])
        person = None if key_id is not None else _requested_by(row[3], row[4], row[5])
        return token.tenant_id, token.run_id, person, key_id


def _verified(credential: str) -> Any:
    """The claims of a run token that is signed by this platform, unexpired and names a run id; else None."""
    secret = os.environ.get("EAP_SECRETS_KEY")  # read per call, as the lookup always did
    token = verify_run_token(signing_key(secret), credential) if secret else None
    if token is None:
        return None
    try:
        uuid.UUID(token.run_id)
    except ValueError:
        return None
    return token


def _requested_by(kind: str | None, principal: str | None, on_behalf_of: str | None) -> str | None:
    """The person an Architect run acts for, from the actor the run recorded: a run started by a user names that user
    (`user:<subject>`); one started by a schedule or a service names whoever that acted for (`on_behalf_of`). None:
    unknown (a legacy run), which the policy engine treats as nobody. A run a key started acts for the key, not for a
    person (`_key_run`): `on_behalf_of` of a tenant key only says who made it."""
    if kind == "user" and principal and principal.startswith("user:"):
        return principal[len("user:"):]
    if kind == "api_key":
        return None
    return on_behalf_of or None

