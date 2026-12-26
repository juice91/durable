"""The OpenFGA policy engine (design 5.4 to 5.6).

Decisions: the principal's tenant roles go with every request as contextual tuples (`user:<subject> admin tenant:<T>`),
so a role change needs no sync; resource links and per-resource grants are stored tuples. Cost: `check` is one call,
`check_many` one BatchCheck (or, above OpenFGA's batch limit, one ListObjects), `filter_ids` one Check (is the caller a
tenant admin) plus one ListObjects. Nothing is cached across requests (a revoked right stops at once).

API keys, and the runs a key started, are decided here too (eap_iam.keys): a tenant key by the actions its scopes list,
with no call; a personal key as its owner, narrowed by its scopes.

Fail closed: any engine failure raises `PolicyUnavailable`; the entry point answers 503. A request the engine cannot even
express (an unknown action, a resource of another tenant) is denied without a call."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from eap_iam import (
    ACCESS_READ,
    ACCESS_USE,
    ACCESS_WRITE,
    MEMORY_ACCESS,
    MEMORY_STORE_KIND,
    All,
    AccessRequirement,
    Decision,
    Grant,
    GRANT_RELATIONS,
    GRANT_SUBJECT_ROLE,
    GRANT_SUBJECT_USER,
    GrantableRelation,
    GrantError,
    MEMBER_ROLES,
    IdFilter,
    Only,
    Principal,
    ResourceCatalog,
    ResourceRef,
    UseGrant,
    USE_RESOURCE_KINDS,
    USE_SUBJECT_KINDS,
    acting_key,
    key_owner,
    key_scope_allows,
    owner_principal,
)

from eap_iam_openfga.client import CheckItem, OpenFgaClient, TupleKey
from eap_iam_openfga.names import (
    KIND_RUN,
    KIND_TENANT,
    ROLE_RELATIONS,
    split_object,
    grant_relation_ok,
    grantable_relations,
    object_ref,
    relation_for,
    requirements,
    strip_object,
    subject_object_ref,
    subject_of,
    tenant_ref,
    user_ref,
)
from eap_iam_openfga.reconcile import add_missing_links

log = logging.getLogger("eap.iam.openfga")

FEATURES = frozenset({"grants", "list_filter", "explain", "contextual_roles", "agent_grants"})
GRANTED_TO = "granted_to"  # agent-bound grants: `agent:<t>/<id> granted_to secret:<t>/<name>`
# A memory store's two grants (`agent:<t>/<id> reader_agent|writer_agent memory_store:<t>/<id>`) and what asks them.
MEMORY_GRANTED = {ACCESS_READ: "reader_agent", ACCESS_WRITE: "writer_agent"}
MEMORY_ASKED = {ACCESS_READ: "can_read_as_agent", ACCESS_WRITE: "can_write_as_agent"}


def _deny(reason: str, **explain: str) -> Decision:
    return Decision(allowed=False, reason=reason, explain=dict(explain))


class OpenFgaPolicy:
    name = "openfga"
    transitional = False
    features = FEATURES

    def __init__(self, client: OpenFgaClient) -> None:
        self.client = client

    # --- who is asking ---------------------------------------------------------------------------------------------

    @staticmethod
    def _user(principal: Principal) -> str | None:
        """The OpenFGA user a decision is for: the principal itself, or for a run the principal it acts for. None when
        there is none, or OpenFGA cannot hold it."""
        subject = principal.on_behalf_of if principal.kind == "run" else principal.subject
        try:
            return None if subject is None else user_ref(subject)
        except GrantError:
            return None

    @staticmethod
    def _contextual(principal: Principal, user: str) -> tuple[TupleKey, ...]:
        tenant = tenant_ref(principal.tenant_id)
        return tuple(TupleKey(user, role, tenant) for role in ROLE_RELATIONS if role in principal.roles)

    @staticmethod
    def _key_decision(principal: Principal, action: str, resource: ResourceRef) -> Decision | None:
        """The decision about a key-bound principal that needs no call, or None for a personal key whose scopes cover
        the action (its owner is asked)."""
        if resource.tenant_id != principal.tenant_id:
            return _deny("deny:cross_tenant")
        if not key_scope_allows(principal, action, resource.kind):
            return _deny("deny:key_scope", action=action, kind=resource.kind)
        if key_owner(principal) is None:
            return Decision(allowed=True, reason="allow:key_scope", explain={"rule": "key_scope"})
        return None

    # --- decisions -------------------------------------------------------------------------------------------------

    def _item(self, principal: Principal, action: str, resource: ResourceRef) -> tuple[CheckItem | None, Decision | None]:
        """The check to make, or the decision that needs no call."""
        if resource.tenant_id != principal.tenant_id:
            return None, _deny("deny:cross_tenant")
        user = self._user(principal)
        if user is None:
            return None, _deny("deny:no_subject")
        relation = relation_for(action, resource.kind, resource.id is not None)
        if relation is None:
            return None, _deny("deny:unknown_action", action=action, kind=resource.kind)
        try:
            if resource.kind == KIND_TENANT or resource.id is None:
                obj = tenant_ref(resource.tenant_id)
            else:
                obj = object_ref(resource)
        except GrantError:
            return None, _deny("deny:invalid_resource", kind=resource.kind)
        return CheckItem(TupleKey(user, relation, obj), self._contextual(principal, user)), None

    @staticmethod
    def _decision(allowed: bool, item: CheckItem) -> Decision:
        relation = item.key.relation
        reason = f"allow:{relation}" if allowed else "deny:no_grant"
        return Decision(allowed=allowed, reason=reason, explain={"relation": relation})

    async def check(self, principal: Principal, action: str, resource: ResourceRef) -> Decision:
        if acting_key(principal) is not None:
            if (decided := self._key_decision(principal, action, resource)) is not None:
                return decided
            principal = owner_principal(principal)
        item, decision = self._item(principal, action, resource)
        if item is None:
            assert decision is not None
            return decision
        return self._decision(await self.client.check(item.key, item.contextual), item)

    async def check_many(
        self, principal: Principal, action: str, resources: Sequence[ResourceRef]
    ) -> dict[str, Decision]:
        out: dict[str, Decision] = {}
        if acting_key(principal) is not None:
            asked: list[ResourceRef] = []
            for resource in resources:
                if (decided := self._key_decision(principal, action, resource)) is not None:
                    out[str(resource.id)] = decided
                else:
                    asked.append(resource)
            if asked:
                out.update(await self.check_many(owner_principal(principal), action, asked))
            return out
        pending: list[tuple[str, CheckItem]] = []
        for resource in resources:
            key = str(resource.id)
            item, decision = self._item(principal, action, resource)
            if item is None:
                assert decision is not None
                out[key] = decision
            elif key not in {k for k, _ in pending}:
                pending.append((key, item))
        if not pending:
            return out
        size = self.client.settings.batch_size
        kinds = {item.key.object.partition(":")[0] for _, item in pending}
        relations = {item.key.relation for _, item in pending}
        if len(pending) > size and len(kinds) == 1 and len(relations) == 1:
            # More than one BatchCheck would take: one ListObjects answers them all (a constant cost). A truncated
            # list falls back to the batches below, so a long list is never read as "not allowed".
            answers = await self._answer_by_listing(principal, pending)
        else:
            answers = None
        if answers is None:
            answers = dict(zip((k for k, _ in pending), await self.client.batch_check([i for _, i in pending]), strict=True))
        for key, item in pending:
            out[key] = self._decision(answers[key], item)
        return out

    async def _answer_by_listing(
        self, principal: Principal, pending: list[tuple[str, CheckItem]]
    ) -> dict[str, bool] | None:
        first = pending[0][1]
        kind = first.key.object.partition(":")[0]
        objects = await self.client.list_objects(first.key.user, first.key.relation, kind, first.contextual)
        if len(objects) >= self.client.settings.list_limit:
            log.warning("openfga list_objects reached its limit (%s); falling back to batch checks", self.client.settings.list_limit)
            return None
        allowed = set(objects)
        return {key: item.key.object in allowed for key, item in pending}

    async def filter_ids(
        self, principal: Principal, action: str, kind: str, candidate_ids: Sequence[str] | None = None
    ) -> IdFilter:
        if acting_key(principal) is not None:
            if not key_scope_allows(principal, action, kind):
                return Only(())
            if key_owner(principal) is None:
                return All()
            principal = owner_principal(principal)
        user = self._user(principal)
        relation = relation_for(action, kind, True)
        if user is None or relation is None or kind in (KIND_TENANT,):
            return Only(())
        contextual = self._contextual(principal, user)
        # A tenant admin holds every action on every resource of the tenant: one Check, no list.
        if await self.client.check(TupleKey(user, "admin", tenant_ref(principal.tenant_id)), contextual):
            return All()
        objects = await self.client.list_objects(user, relation, kind, contextual)
        ids = [i for o in objects if (i := strip_object(o, kind, principal.tenant_id)) is not None]
        candidates = None if candidate_ids is None else list(dict.fromkeys(candidate_ids))
        if len(objects) < self.client.settings.list_limit:
            if candidates is None:
                return Only(tuple(ids))
            wanted = set(ids)
            return Only(tuple(c for c in candidates if c in wanted))
        log.warning("openfga list_objects reached its limit (%s) for kind %s", self.client.settings.list_limit, kind)
        if candidates is None:
            # No page to check: the answer is the part the engine returned, which can only hide rows, never show one.
            return Only(tuple(ids))
        items = []
        for c in candidates:
            try:
                obj = object_ref(ResourceRef(kind, c, principal.tenant_id))
            except GrantError:
                continue
            items.append((c, CheckItem(TupleKey(user, relation, obj), contextual)))
        answers = await self.client.batch_check([i for _, i in items])
        return Only(tuple(c for (c, _), ok in zip(items, answers, strict=True) if ok))

    # --- resources and grants --------------------------------------------------------------------------------------

    async def register_resource(
        self, resource: ResourceRef, creator: str | None = None, parent: ResourceRef | None = None
    ) -> None:
        """Link a new resource to its tenant and make `creator` its owner (a run: link it to its parent). Idempotent."""
        obj = object_ref(resource)
        tenant = tenant_ref(resource.tenant_id)
        writes: list[TupleKey] = []
        if resource.kind == KIND_RUN:
            if parent is None or parent.kind not in ("agent", "workflow") or parent.tenant_id != resource.tenant_id:
                raise GrantError("invalid_resource", "a run is registered with its agent or workflow")
            writes.append(TupleKey(subject_object_ref(parent), "parent", obj))
        elif resource.kind == KIND_TENANT:
            raise GrantError("invalid_resource", "a tenant is not registered")
        else:
            writes.append(TupleKey(tenant, "tenant", obj))
            if creator:
                writes.append(TupleKey(user_ref(creator), "owner", obj))
        await self.client.write(writes)

    async def reconcile_links(self, catalog: ResourceCatalog) -> dict[str, dict[str, int]]:
        """Add the missing tenant links of every resource the catalog lists (additive; see `reconcile`)."""
        return await add_missing_links(self.client, catalog)

    async def unregister_resource(self, resource: ResourceRef) -> None:
        """Delete every tuple of the resource (links and grants), and for an agent or workflow the run links below it."""
        obj = object_ref(resource)
        found = await self.client.read({"object": obj})
        if resource.kind in ("agent", "workflow"):
            found += await self.client.read({"user": obj, "object": f"{KIND_RUN}:"})
            # What this agent or workflow was granted to use goes with it.
            for kind in USE_RESOURCE_KINDS:
                if kind != MEMORY_STORE_KIND or resource.kind == "agent":
                    found += await self.client.read({"user": obj, "object": f"{kind}:"})
        if found:
            await self.client.write(deletes=found)

    def grantable(self, kind: str) -> list[GrantableRelation]:
        return grantable_relations(kind)

    def requirements(self, action: str, kind: str, has_id: bool) -> AccessRequirement | None:
        return requirements(action, kind, has_id)

    def _grant_key(self, grant: Grant) -> TupleKey:
        if grant.subject_type not in (GRANT_SUBJECT_USER, GRANT_SUBJECT_ROLE):
            raise GrantError("invalid_subject", "a grant names a user or a role")
        role = grant.subject_type == GRANT_SUBJECT_ROLE
        if not grant_relation_ok(grant.resource.kind, grant.relation, role):
            allowed = ", ".join(g.relation for g in grantable_relations(grant.resource.kind) if g.roles or not role)
            raise GrantError(
                "invalid_relation",
                f"{grant.relation!r} cannot be granted to a {grant.subject_type} on a {grant.resource.kind} (allowed: {allowed or 'none'})",
            )
        obj = object_ref(grant.resource)
        if not role:
            return TupleKey(user_ref(grant.subject), grant.relation, obj)
        if grant.subject not in MEMBER_ROLES:
            raise GrantError("invalid_subject", f"a role is one of {', '.join(MEMBER_ROLES)}")
        # Everyone holding the role in the resource's own tenant (the role arrives as a contextual tuple per request).
        return TupleKey(f"{tenant_ref(grant.resource.tenant_id)}#{grant.subject}", grant.relation, obj)

    async def grant(self, grant: Grant) -> None:
        await self.client.write([self._grant_key(grant)])

    async def revoke(self, grant: Grant) -> None:
        await self.client.write(deletes=[self._grant_key(grant)])

    async def list_grants(self, resource: ResourceRef) -> list[Grant]:
        obj = object_ref(resource)
        tuples = await self.client.read({"object": obj})
        roles = {f"{tenant_ref(resource.tenant_id)}#{role}": role for role in MEMBER_ROLES}
        grants: list[Grant] = []
        for t in tuples:
            if t.relation not in GRANT_RELATIONS:
                continue
            if (subject := subject_of(t.user)) is not None:
                grants.append(Grant(subject, t.relation, resource))
            elif t.user in roles:
                grants.append(Grant(roles[t.user], t.relation, resource, subject_type=GRANT_SUBJECT_ROLE))
        return sorted(grants, key=lambda g: (g.relation, g.subject_type, g.subject))

    # --- agent-bound grants (docs/iam.md, "Agent and workflow grants") ----------------------------------------------

    @staticmethod
    def _use_key(grant: UseGrant) -> TupleKey:
        """The tuple a grant is stored as. A memory store is granted to an agent, for `read` or `write`; everything else
        has one grant."""
        kind = grant.resource.kind
        if grant.subject.kind not in USE_SUBJECT_KINDS or kind not in USE_RESOURCE_KINDS:
            raise GrantError("invalid_relation", "an agent or workflow may be granted an MCP server, a secret or a connection")
        if kind == MEMORY_STORE_KIND:
            if grant.subject.kind != "agent" or grant.access not in MEMORY_ACCESS:
                raise GrantError("invalid_relation", "a memory store is granted to an agent, for read or write")
            relation = MEMORY_GRANTED[grant.access]
        elif grant.access != ACCESS_USE:
            raise GrantError("invalid_relation", f"a {kind} grant has no {grant.access!r} access")
        else:
            relation = GRANTED_TO
        if grant.subject.tenant_id != grant.resource.tenant_id:
            raise GrantError("invalid_resource", "a grant stays inside one tenant")
        return TupleKey(subject_object_ref(grant.subject), relation, object_ref(grant.resource))

    @classmethod
    def _use_keys(cls, grant: UseGrant) -> list[TupleKey]:
        """Every tuple the pair (subject, resource) can hold: what a revoke removes."""
        if grant.resource.kind != MEMORY_STORE_KIND:
            return [cls._use_key(grant)]
        return [cls._use_key(UseGrant(grant.subject, grant.resource, access)) for access in MEMORY_ACCESS]

    async def grant_use(self, grant: UseGrant) -> None:
        key = self._use_key(grant)
        others = [k for k in self._use_keys(grant) if k != key]  # an agent holds read or write, never both
        await self.client.write([key], deletes=others)

    async def revoke_use(self, grant: UseGrant) -> None:
        if grant.resource.kind == MEMORY_STORE_KIND:
            grant = UseGrant(grant.subject, grant.resource, ACCESS_READ)
        await self.client.write(deletes=self._use_keys(grant))

    async def may_use(self, grant: UseGrant) -> bool:
        key = self._use_key(grant)
        relation = MEMORY_ASKED[grant.access] if grant.resource.kind == MEMORY_STORE_KIND else "can_use_as_agent"
        return await self.client.check(TupleKey(key.user, relation, key.object), ())

    async def used_by(self, subject: ResourceRef, kind: str, access: str | None = None) -> list[str]:
        """The ids of `kind` the agent or workflow may use: one ListObjects (`can_use_as_agent`; a memory store:
        `can_read_as_agent`, or `can_write_as_agent` for `access="write"`). An id the platform could not have made
        (another tenant) never comes back."""
        memory = kind == MEMORY_STORE_KIND
        if subject.kind not in USE_SUBJECT_KINDS or kind not in USE_RESOURCE_KINDS or (memory and subject.kind != "agent"):
            raise GrantError("invalid_relation", "an agent or workflow may use an MCP server, a secret or a connection")
        if (access or ACCESS_READ) not in MEMORY_ACCESS or (access is not None and not memory):
            raise GrantError("invalid_relation", f"a {kind} grant has no {access!r} access")
        relation = MEMORY_ASKED[access or ACCESS_READ] if memory else "can_use_as_agent"
        objects = await self.client.list_objects(object_ref(subject), relation, kind, ())
        if len(objects) >= self.client.settings.list_limit:
            log.warning("openfga list_objects reached its limit (%s) for agent grants", self.client.settings.list_limit)
        return sorted(i for o in objects if (i := strip_object(o, kind, subject.tenant_id)) is not None)

    async def grantees(self, resource: ResourceRef) -> list[ResourceRef]:
        if resource.kind not in USE_RESOURCE_KINDS:
            raise GrantError("invalid_relation", "only an MCP server, a secret, a memory store or a connection has grantees")
        granted = tuple(MEMORY_GRANTED.values()) if resource.kind == MEMORY_STORE_KIND else (GRANTED_TO,)
        found = []
        for relation in granted:
            found += await self.client.read({"object": object_ref(resource), "relation": relation})
        out: set[ResourceRef] = set()
        for t in found:
            parts = split_object(t.user)
            if t.relation in granted and parts and parts[1] == resource.tenant_id and parts[0] in USE_SUBJECT_KINDS:
                out.add(ResourceRef(parts[0], parts[2], resource.tenant_id))
        return sorted(out, key=lambda r: (r.kind, str(r.id)))
