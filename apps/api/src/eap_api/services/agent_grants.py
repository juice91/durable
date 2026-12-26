"""Agent-bound grants (docs/iam.md, "Agent and workflow grants"): an admin authorises an agent or a workflow to use an
MCP server, a named secret or a connection (Settings -> Connections), or an agent to read (or read and write) a shared
memory store. The grant is a stored tuple in the policy engine; every grant and revoke leaves an audit row.

Who may grant: whoever holds `grant_use` on the resource; a connection has no access of its own, so it is the tenant's
`manage_connections`.

Two entry points use it:

* the Access section of an agent or workflow (`status`, `grant`, `revoke`; reading is open to whoever may read the
  subject, writing is for admins only, the model's `can_grant_use`);
* the publish of a new version (`plan`, `require_approvable`, `apply`): what the version newly uses is listed on the
  publish card, an admin's approval is the grant, and a person who is not an admin cannot approve such a publish.

With an engine that keeps no grants (`openaccess`) there is nothing to list or write: `plan` is None and `status` says
the section is not available. Whether the worker enforces the grants at run time is a separate switch
(`EAP_AGENT_GRANTS_ENFORCE`, docs/iam.md)."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from eap_iam import (
    ACCESS_READ,
    ACCESS_USE,
    ACCESS_WRITE,
    CONNECTION_KIND,
    MEMORY_STORE_KIND,
    USE_SUBJECT_KINDS,
    enforcement_requested,
)
from eap_run_store import AuditEntry, AuditStore, SharedMemoryStore
from eap_run_store.agent_checks import agent_secret_warnings
from eap_run_store.kb_sources import ConnectionStore
from eap_run_store.secrets import SecretStore, TenantSecretModel
from eap_run_store.sub_workflows import referenced_specs, tool_workflow_specs
from eap_schemas.permissions import GrantUses, grant_uses
from eap_schemas.secrets import is_secret_name
from sqlalchemy import select
from sqlalchemy.orm import Session

from eap_api.mcp_servers.models import McpServerModel, McpServerSecretModel
from eap_api.services.access import Access, AccessBound
from eap_api.services.errors import Forbidden, InvalidInput, NotFound, ServiceError, Unavailable

log = logging.getLogger("eap_api.agent_grants")

ACTION_GRANT = "grant_agent_use"
ACTION_REVOKE = "revoke_agent_use"
APPROVAL_REQUIRED = "grant_approval_required"
GRANTS_UNAVAILABLE = "grants_unavailable"
_MODE_WORDS = {"read": "read", "read_write": "read and write"}


@dataclass(frozen=True)
class PublishGrants:
    """What a version newly uses and no grant covers yet: the servers and connections (id and name), the secret names and
    the memory stores (id, name, mode; `previous` is the access the agent already holds, restored if the approval is undone)."""

    subject_kind: str
    subject_id: str
    mcp_servers: tuple[dict[str, str], ...] = ()
    secrets: tuple[str, ...] = ()
    can_approve: bool = True
    dynamic: bool = False
    memory_stores: tuple[dict[str, str], ...] = ()
    # `{code, path, message}` about the agent's secrets (names only). Advice: it grants nothing and blocks nothing.
    warnings: tuple[dict[str, str], ...] = ()
    connections: tuple[dict[str, str], ...] = ()

    def __bool__(self) -> bool:
        return bool(self.mcp_servers or self.secrets or self.memory_stores or self.connections)

    def describe(self) -> str:
        parts = [f"MCP server `{m['name']}`" for m in self.mcp_servers] + [f"secret `{n}`" for n in self.secrets]
        parts += [f"connection `{c['name']}`" for c in self.connections]
        parts += [f"memory store `{s['name']}` ({_MODE_WORDS[s['mode']]})" for s in self.memory_stores]
        return ", ".join(parts)

    @staticmethod
    def card(plans: Sequence[PublishGrants]) -> dict[str, Any]:
        """The publish card's line (`to_json`) for one approval that publishes one or several definitions."""
        stores: dict[str, dict[str, str]] = {}
        for found in (s for p in plans for s in p.memory_stores):
            if found["id"] not in stores or found["mode"] == "read_write":
                stores[found["id"]] = found
        return PublishGrants(
            plans[0].subject_kind,
            plans[0].subject_id,
            tuple({m["id"]: m for p in plans for m in p.mcp_servers}.values()),
            tuple(sorted({n for p in plans for n in p.secrets})),
            can_approve=all(p.can_approve for p in plans),
            dynamic=any(p.dynamic for p in plans),
            memory_stores=tuple(stores.values()),
            warnings=tuple({(w["code"], w["path"]): w for p in plans for w in p.warnings}.values()),
            connections=tuple({c["id"]: c for p in plans for c in p.connections}.values()),
        ).to_json()

    def to_json(self) -> dict[str, Any]:
        newly: dict[str, Any] = {"mcp_servers": [m["name"] for m in self.mcp_servers], "secrets": list(self.secrets)}
        if self.connections:  # only then: a card without connections reads as it always did
            newly["connections"] = [c["name"] for c in self.connections]
        if self.memory_stores:  # only then: a card without shared memory reads as it always did
            newly["memory_stores"] = [{"name": s["name"], "mode": s["mode"]} for s in self.memory_stores]
        return {
            "newly_uses": newly,
            "can_approve": self.can_approve,
            "dynamic": self.dynamic,
            "message": (
                f"This version newly uses {self.describe()}. Approving grants them."
                if self
                else None
            ),
            **({"warnings": [dict(w) for w in self.warnings]} if self.warnings else {}),
        }


class AgentGrantService(AccessBound):
    def __init__(self, db: Session, access: Access | None = None, audit: AuditStore | None = None) -> None:
        self.db = db
        self._access = access
        self._audit = audit

    # -- the subject and the resources ----------------------------------------------------------------------------

    @property
    def supported(self) -> bool:
        return self._access is not None and self._access.supports_grants

    def _tenant(self) -> str:
        assert self._access is not None
        return self._access.tenant_id

    def _check_subject(self, kind: str, subject_id: str, action: str = "read") -> None:
        if kind not in USE_SUBJECT_KINDS:
            raise InvalidInput(f"grants belong to an agent or a workflow, not a {kind}", code="invalid_subject")
        if self._access is not None:
            self._access.require(action, kind, subject_id)

    def _servers(self) -> dict[str, dict[str, str]]:
        """name -> {id, name} of the tenant's registered MCP servers."""
        rows = self.db.execute(
            select(McpServerModel.id, McpServerModel.name).where(McpServerModel.tenant_id == self._tenant())
        ).all()
        return {r.name: {"id": str(r.id), "name": r.name} for r in rows}

    def _secret_names(self) -> set[str]:
        return set(self.db.scalars(select(TenantSecretModel.name).where(TenantSecretModel.tenant_id == self._tenant())).all())

    def _uses(self, subject_kind: str, spec: dict[str, Any]) -> GrantUses:
        """What a spec uses. A workflow also uses what the workflows it runs use, and an agent what its workflow tools
        use: a child workflow run gets the parent's grants intersected with its own (docs/iam.md, "Sub-workflows"), so
        the parent needs them too."""
        found = [grant_uses(spec, subject_kind)]  # type: ignore[arg-type]
        if subject_kind == "workflow":
            found += [grant_uses(child, "workflow") for child in referenced_specs(self.db.connection(), self._tenant(), spec)]
        else:  # workflows as tools: each child run gets the agent run's grants intersected with the workflow's own
            found += [grant_uses(child, "workflow") for child in tool_workflow_specs(self.db.connection(), self._tenant(), spec)]
        return GrantUses(
            mcp_servers=tuple(sorted({name for uses in found for name in uses.mcp_servers})),
            secrets=tuple(sorted({name for uses in found for name in uses.secrets})),
            dynamic=any(uses.dynamic for uses in found),
            memory_stores=found[0].memory_stores,  # an agent's own: a workflow attaches none
            connections=tuple(sorted({name for uses in found for name in uses.connections})),
        )

    def _engine(self) -> Any:
        """The engine the stores read through: the session's bind is a connection when the session runs inside a larger
        publish (the Architect's save), and the stores open their own connections."""
        return self.db.get_bind().engine

    def _connections(self) -> dict[str, str]:
        """name -> id of the tenant's connections."""
        return {c.name: c.id for c in ConnectionStore(self._engine()).list(self._tenant())}

    def _stores(self) -> list[dict[str, Any]]:
        """The tenant's shared memory stores, archived ones included, live ones first (a name is unique among those)."""
        found = SharedMemoryStore(self._engine()).list(self._tenant(), include_archived=True)
        return sorted(found, key=lambda s: s["archived"])

    def _bound_credentials(self, server_ids: list[str]) -> dict[str, list[str]]:
        """The names of the credentials each server carries (header and env names, never a value)."""
        if not server_ids:
            return {}
        rows = self.db.execute(
            select(McpServerSecretModel.server_id, McpServerSecretModel.header_name).where(
                McpServerSecretModel.tenant_id == self._tenant(), McpServerSecretModel.server_id.in_(server_ids)
            )
        ).all()
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(str(r.server_id), []).append(r.header_name)
        return {k: sorted(v) for k, v in out.items()}

    def _resolve(self, kind: str, name: str) -> tuple[str, str]:
        """(object id, display name) of a server, a connection or a memory store (by name or id) or a secret (by name);
        NotFound when there is none."""
        if kind == "mcp_server":
            servers = self._servers()
            if name in servers:
                return servers[name]["id"], name
            for s in servers.values():
                if s["id"] == name:
                    return s["id"], s["name"]
            raise NotFound("MCP server not found")
        if kind == CONNECTION_KIND:
            connections = self._connections()
            if name in connections:
                return connections[name], name
            for found, connection_id in connections.items():
                if connection_id == name:
                    return connection_id, found
            raise NotFound("connection not found")
        if kind == "secret":
            if not is_secret_name(name) or name not in self._secret_names():
                raise NotFound("secret not found")
            return name, name
        if kind == MEMORY_STORE_KIND:
            stores = self._stores()
            for s in [*(s for s in stores if s["id"] == name), *(s for s in stores if s["name"] == name)]:
                return s["id"], s["name"]
            raise NotFound("Memory store not found")
        raise InvalidInput(
            "a grant names an MCP server, a secret, a connection or a memory store", code="invalid_resource_kind"
        )

    # -- audit ----------------------------------------------------------------------------------------------------

    def _record(self, action: str, subject_kind: str, subject_id: str, kind: str, name: str, reason: str | None) -> None:
        if self._audit is None or self._access is None:
            return
        principal = self._access.principal
        detail: dict[str, Any] = {"name": f"{kind}:{name}"}
        if reason:
            detail["reason"] = reason
        try:
            self._audit.record(AuditEntry(
                tenant_id=principal.tenant_id, actor_kind=principal.kind, actor_subject=principal.subject,
                on_behalf_of=principal.on_behalf_of, action=action, outcome="success",
                resource_kind=subject_kind, resource_id=subject_id, detail=detail,
            ))
        except Exception:  # noqa: BLE001 - the grant itself is made; the row is best effort, like every audit write
            log.exception("audit_log write failed for %s", action)

    def _granted_when(self, subject_kind: str, subject_id: str) -> dict[str, dict[str, Any]]:
        """`kind:name` -> who granted it last and when, from the audit rows (the tuple itself has no author)."""
        if self._audit is None:
            return {}
        rows, _ = self._audit.list(
            self._tenant(), action=ACTION_GRANT, resource_kind=subject_kind, resource_id=subject_id, limit=200
        )
        out: dict[str, dict[str, Any]] = {}
        for row in rows:  # newest first
            key = (row.get("detail") or {}).get("name")
            if isinstance(key, str) and key not in out:
                out[key] = {"granted_by": row["actor_subject"], "granted_at": row["at"].isoformat()}
        return out

    # -- the Access section ---------------------------------------------------------------------------------------

    def status(self, subject_kind: str, subject_id: str, latest_spec: dict[str, Any] | None = None) -> dict[str, Any]:
        """The grants of an agent or workflow, for whoever may read it. `latest_spec`: the newest published version's spec
        (a grant it no longer uses reads "unused by the latest version")."""
        self._check_subject(subject_kind, subject_id)
        can_manage = self._can_manage()
        base: dict[str, Any] = {
            "subject": {"kind": subject_kind, "id": subject_id},
            "supported": self.supported, "enforced": self.supported and enforcement_requested(),
            "can_manage": can_manage, "grants": [], "options": None,
        }
        if not self.supported:
            return base
        assert self._access is not None
        server_ids = self._access.used_by(subject_kind, subject_id, "mcp_server")
        secret_ids = self._access.used_by(subject_kind, subject_id, "secret")
        servers_by_id = {s["id"]: s["name"] for s in self._servers().values()}
        creds = self._bound_credentials([i for i in server_ids if i in servers_by_id])
        used = self._uses(subject_kind, latest_spec) if latest_spec is not None else None
        when = self._granted_when(subject_kind, subject_id)
        grants: list[dict[str, Any]] = []
        for sid in server_ids:
            if sid not in servers_by_id:
                continue  # a server deleted since: its tuples go with it; never show an id with no name
            name = servers_by_id[sid]
            grants.append({
                "kind": "mcp_server", "id": sid, "name": name, "credentials": creds.get(sid, []),
                "used_by_latest": None if used is None else bool({name, sid} & set(used.mcp_servers)), **when.get(f"mcp_server:{name}", {}),
            })
        for name in secret_ids:
            grants.append({
                "kind": "secret", "id": name, "name": name, "credentials": [],
                "used_by_latest": None if used is None else name in used.secrets, **when.get(f"secret:{name}", {}),
            })
        connections = {cid: name for name, cid in self._connections().items()}
        for cid in self._granted_connections(subject_kind, subject_id) if connections else ():
            if cid not in connections:
                continue  # a connection deleted since
            name = connections[cid]
            grants.append({
                "kind": CONNECTION_KIND, "id": cid, "name": name, "credentials": [],
                "used_by_latest": None if used is None else name in used.connections,
                **when.get(f"{CONNECTION_KIND}:{name}", {}),
            })
        stores = {s["id"]: s for s in self._stores()} if subject_kind == "agent" else {}
        if stores:
            writes = set(self._access.used_by(subject_kind, subject_id, MEMORY_STORE_KIND, ACCESS_WRITE))
            latest = None if used is None else {store_id for store_id, _mode in used.memory_stores}
            for sid in self._access.used_by(subject_kind, subject_id, MEMORY_STORE_KIND):
                if sid not in stores:
                    continue
                name = stores[sid]["name"]
                grants.append({
                    "kind": MEMORY_STORE_KIND, "id": sid, "name": name, "credentials": [],
                    "access": ACCESS_WRITE if sid in writes else ACCESS_READ,
                    "used_by_latest": None if latest is None else sid in latest,
                    **when.get(f"{MEMORY_STORE_KIND}:{name}", {}),
                })
        base["grants"] = sorted(grants, key=lambda g: (g["kind"], g["name"]))
        if can_manage:
            base["options"] = {
                "mcp_servers": sorted(servers_by_id.values()), "secrets": sorted(self._secret_names()),
            }
            if connections and self._access.allowed("manage_connections", "tenant", None):
                base["options"]["connections"] = sorted(connections.values())
            live = sorted(s["name"] for s in stores.values() if not s["archived"])
            if live:
                base["options"]["memory_stores"] = live
        return base

    def _granted_connections(self, subject_kind: str, subject_id: str) -> list[str]:
        """The ids the subject is granted. A policy model that does not know connections yet costs this list only, never
        the rest of the section."""
        assert self._access is not None
        try:
            return self._access.used_by(subject_kind, subject_id, CONNECTION_KIND)
        except ServiceError:
            log.warning("connection grants: the policy engine could not answer for %s %s", subject_kind, subject_id)
            return []

    def _require_grant(self, access: Access, kind: str, resource_id: str) -> None:
        """NotFound / Forbidden unless the caller may grant (or revoke) this resource."""
        if kind == CONNECTION_KIND:
            access.require("manage_connections", "tenant", None)
        else:
            access.require("grant_use", kind, resource_id)

    def _may_grant(self, kind: str, resource_id: str) -> bool:
        assert self._access is not None
        if kind == CONNECTION_KIND:
            return self._access.allowed("manage_connections", "tenant", None)
        return self._access.allowed("grant_use", kind, resource_id)

    def _can_manage(self) -> bool:
        return self._access is None or self._access.allowed("manage_settings", "tenant", None)

    def _require_supported(self) -> Access:
        if not self.supported:
            raise Unavailable("the active policy engine keeps no per-agent grants", code=GRANTS_UNAVAILABLE)
        assert self._access is not None
        return self._access

    def grant(
        self, subject_kind: str, subject_id: str, kind: str, name: str, reason: str | None = None,
        access_mode: str | None = None,
    ) -> dict[str, Any]:
        """Authorise the agent or workflow to use the server or secret, or the agent to read (`access_mode` "read", the
        default) or read and write ("write") the memory store. Admin only; idempotent."""
        access = self._require_supported()
        self._check_subject(subject_kind, subject_id)
        memory = kind == MEMORY_STORE_KIND
        if memory and subject_kind != "agent":
            raise InvalidInput("a memory store is granted to agents only", code="invalid_subject")
        if access_mode is not None and not memory:
            raise InvalidInput(f"a {kind} grant has no access mode", code="invalid_access")
        resource_id, display = self._resolve(kind, name)
        self._require_grant(access, kind, resource_id)  # NotFound / Forbidden: only an admin grants
        if kind == "secret" and SecretStore(self._engine(), None).reserved(access.tenant_id, [resource_id]):
            raise InvalidInput(
                "this secret is the client secret of an OAuth client; nothing may be granted it", code="secret_reserved"
            )
        if memory and SharedMemoryStore(self._engine()).get(access.tenant_id, resource_id)["archived"]:
            raise InvalidInput("this memory store is archived; nothing may be granted it", code="memory_store_archived")
        mode = (access_mode or ACCESS_READ) if memory else ACCESS_USE
        access.grant_use(subject_kind, subject_id, kind, resource_id, mode)
        self._record(ACTION_GRANT, subject_kind, subject_id, kind, display, reason)
        return {"kind": kind, "id": resource_id, "name": display, **({"access": mode} if memory else {})}

    def revoke(self, subject_kind: str, subject_id: str, kind: str, name: str, reason: str | None = None) -> None:
        access = self._require_supported()
        self._check_subject(subject_kind, subject_id)
        resource_id, display = self._resolve(kind, name)
        self._require_grant(access, kind, resource_id)
        access.revoke_use(subject_kind, subject_id, kind, resource_id)
        self._record(ACTION_REVOKE, subject_kind, subject_id, kind, display, reason)

    # -- publish --------------------------------------------------------------------------------------------------

    def plan(self, subject_kind: str, subject_id: str, spec: dict[str, Any] | None) -> PublishGrants | None:
        """What `spec` newly uses (no grant yet), or None when the engine keeps no grants or there is no caller to check."""
        if not self.supported or self._access is None or spec is None:
            return None
        uses = self._uses(subject_kind, spec)
        warnings = (
            tuple(self.secret_warnings(self._tenant(), subject_id, spec)) if subject_kind == "agent" else ()
        )
        if not uses:
            return PublishGrants(subject_kind, subject_id, dynamic=uses.dynamic, warnings=warnings)
        servers = self._servers()
        # A spec names a server by name; an `mcp_tool` step may also name it by id.
        by_id = {s["id"]: s for s in servers.values()}
        used = {s["id"]: s for n in uses.mcp_servers if (s := servers.get(n) or by_id.get(n)) is not None}
        granted_servers = set(self._access.used_by(subject_kind, subject_id, "mcp_server")) if uses.mcp_servers else set()
        granted_secrets = set(self._access.used_by(subject_kind, subject_id, "secret")) if uses.secrets else set()
        new_servers = tuple(s for server_id, s in used.items() if server_id not in granted_servers)
        known_secrets = self._secret_names() if uses.secrets else set()
        # A secret reserved for an OAuth client is granted to nothing, by a publish either (as `grant`).
        reserved = SecretStore(self._engine(), None).reserved(self._tenant(), uses.secrets) if uses.secrets else set()
        new_secrets = tuple(
            n for n in uses.secrets if n in known_secrets and n not in granted_secrets and n not in reserved)
        new_connections = self._new_connections(subject_kind, subject_id, uses)
        new_stores = self._new_stores(subject_kind, subject_id, uses)
        can = (
            all(self._may_grant("mcp_server", s["id"]) for s in new_servers)
            and all(self._may_grant("secret", n) for n in new_secrets)
            and all(self._may_grant(CONNECTION_KIND, c["id"]) for c in new_connections)
            and all(self._may_grant(MEMORY_STORE_KIND, s["id"]) for s in new_stores)
        )
        return PublishGrants(
            subject_kind, subject_id, new_servers, new_secrets, can_approve=can, dynamic=uses.dynamic,
            memory_stores=new_stores, warnings=warnings, connections=new_connections,
        )

    def secret_warnings(
        self, tenant_id: str, subject_id: str | None, spec: dict[str, Any] | None,
    ) -> list[dict[str, str]]:
        """The warnings about the secrets of an agent's spec (`eap_run_store.agent_checks.agent_secret_warnings`);
        `subject_id` None: an agent that has no grants yet. Prose is warned about only where the grants are kept and
        enforced, so where a call would be refused."""
        granted: set[str] | None = None
        if self.supported and self._access is not None and enforcement_requested():
            try:
                granted = set() if subject_id is None else set(self._access.used_by("agent", subject_id, "secret"))
            except ServiceError:  # advice only: an engine that cannot answer never fails a read of the agent
                log.warning("secret warnings: the policy engine could not answer for agent %s", subject_id)
        return agent_secret_warnings(self.db.connection(), tenant_id, spec, granted)

    def _new_connections(self, subject_kind: str, subject_id: str, uses: GrantUses) -> tuple[dict[str, str], ...]:
        """The connections used that no grant covers. A name the tenant does not have is left out."""
        if not uses.connections:
            return ()
        assert self._access is not None
        granted = set(self._access.used_by(subject_kind, subject_id, CONNECTION_KIND))
        known = self._connections()
        return tuple(
            {"id": known[n], "name": n} for n in uses.connections if n in known and known[n] not in granted
        )

    def _new_stores(self, subject_kind: str, subject_id: str, uses: GrantUses) -> tuple[dict[str, str], ...]:
        """The attached stores no grant covers: a read use is covered by either grant, a read and write use by a write
        grant only. A store the tenant has no live row of is left to the publish check (422)."""
        if not uses.memory_stores or subject_kind != "agent":
            return ()
        assert self._access is not None
        readable = set(self._access.used_by(subject_kind, subject_id, MEMORY_STORE_KIND))
        writable = set(self._access.used_by(subject_kind, subject_id, MEMORY_STORE_KIND, ACCESS_WRITE))
        live = {s["id"]: s["name"] for s in self._stores() if not s["archived"]}
        new: list[dict[str, str]] = []
        for store_id, mode in uses.memory_stores:
            held = writable if mode == "read_write" else readable
            if store_id in live and store_id not in held:
                new.append({
                    "id": store_id, "name": live[store_id], "mode": mode,
                    **({"previous": ACCESS_READ} if store_id in readable else {}),
                })
        return tuple(new)

    def require_approvable(self, plan: PublishGrants | None) -> None:
        """A publish that newly uses an ungranted server, secret, connection or memory store can be approved by an admin
        only."""
        if plan and not plan.can_approve:
            raise Forbidden(
                f"This version newly uses {plan.describe()}. Approving the publish grants them, so an admin must approve it.",
                code=APPROVAL_REQUIRED,
            )

    def apply(self, plan: PublishGrants | None, reason: str) -> None:
        """Write the grants of an approved publish (the caller checked `require_approvable`)."""
        if not plan or self._access is None:
            return
        for server in plan.mcp_servers:
            self._access.grant_use(plan.subject_kind, plan.subject_id, "mcp_server", server["id"])
            self._record(ACTION_GRANT, plan.subject_kind, plan.subject_id, "mcp_server", server["name"], reason)
        for name in plan.secrets:
            self._access.grant_use(plan.subject_kind, plan.subject_id, "secret", name)
            self._record(ACTION_GRANT, plan.subject_kind, plan.subject_id, "secret", name, reason)
        for connection in plan.connections:
            self._access.grant_use(plan.subject_kind, plan.subject_id, CONNECTION_KIND, connection["id"])
            self._record(ACTION_GRANT, plan.subject_kind, plan.subject_id, CONNECTION_KIND, connection["name"], reason)
        for store in plan.memory_stores:
            mode = ACCESS_WRITE if store["mode"] == "read_write" else ACCESS_READ
            self._access.grant_use(plan.subject_kind, plan.subject_id, MEMORY_STORE_KIND, store["id"], mode)
            self._record(ACTION_GRANT, plan.subject_kind, plan.subject_id, MEMORY_STORE_KIND, store["name"], reason)

    def undo(self, plan: PublishGrants | None) -> None:
        """Take back what `apply` wrote (the approval it belonged to was not recorded). Best effort: a failure is logged."""
        if not plan or self._access is None:
            return
        try:
            for server in plan.mcp_servers:
                self._access.revoke_use(plan.subject_kind, plan.subject_id, "mcp_server", server["id"])
                self._record(ACTION_REVOKE, plan.subject_kind, plan.subject_id, "mcp_server", server["name"], "approval not recorded")
            for name in plan.secrets:
                self._access.revoke_use(plan.subject_kind, plan.subject_id, "secret", name)
                self._record(ACTION_REVOKE, plan.subject_kind, plan.subject_id, "secret", name, "approval not recorded")
            for connection in plan.connections:
                self._access.revoke_use(plan.subject_kind, plan.subject_id, CONNECTION_KIND, connection["id"])
                self._record(
                    ACTION_REVOKE, plan.subject_kind, plan.subject_id, CONNECTION_KIND, connection["name"],
                    "approval not recorded",
                )
            for store in plan.memory_stores:
                if store.get("previous"):  # it could read before: put that grant back
                    self._access.grant_use(
                        plan.subject_kind, plan.subject_id, MEMORY_STORE_KIND, store["id"], store["previous"]
                    )
                else:
                    self._access.revoke_use(plan.subject_kind, plan.subject_id, MEMORY_STORE_KIND, store["id"])
                self._record(
                    ACTION_REVOKE, plan.subject_kind, plan.subject_id, MEMORY_STORE_KIND, store["name"],
                    "approval not recorded",
                )
        except Exception:  # noqa: BLE001
            log.exception("could not take back grants of an approval that was not recorded")
