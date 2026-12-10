"""Where a tenant secret is used, and which secrets an agent or workflow uses (docs/secrets.md).

Computed on read from the stored definitions; nothing is indexed. A reference is `secret:<name>` in an agent's or a
workflow's draft or published spec (prose aside: eap_schemas.permissions), directly or through the published workflows
it runs; a managed MCP server's environment; a server's sealed headers (opened to read the names only); a source
connection; a webhook trigger; an OAuth client. A name computed at run time cannot be seen.

A caller is told only about the resources it may read. `unused` is the one tenant-wide answer: it is false while
anything not archived refers to the secret, seen by the caller or not, so a cleanup never deletes what is in use."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from eap_api.mcp_servers import managed
from eap_api.mcp_servers.models import McpServerModel, McpServerSecretModel
from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.errors import InvalidInput, NotFound
from eap_run_store.connected_accounts import ConnectedAccountStore
from eap_run_store.kb_sources import ConnectionStore
from eap_run_store.mcp_headers import referenced_names
from eap_run_store.secret_usages import PublishedWorkflow, SecretUsageStore, StoredDefinition
from eap_run_store.secrets import SecretStore
from eap_run_store.webhooks import WebhookStore
from eap_schemas.permissions import grant_uses
from eap_schemas.secrets import is_secret_name, is_secret_ref
from eap_schemas.workflows import WorkflowSpec, sub_workflow_refs
from eap_secrets import Keyring, SecretsError, load_keyring

_DEFINITION_NOT_FOUND = {"agent": "Agent not found", "workflow": "Workflow not found"}


def platform_keyring() -> Keyring | None:
    try:
        return load_keyring()
    except SecretsError:
        return None


def spec_secrets(spec: Any, kind: str) -> set[str]:
    return set(grant_uses(spec, kind).secrets) if isinstance(spec, dict) else set()  # type: ignore[arg-type]


def _child_refs(spec: Any, kind: str) -> list[tuple[str, int | None]]:
    """`(workflow id, pinned version)` of the workflows a spec runs: an agent's workflow tools, a workflow's
    `workflow` steps at every depth."""
    if not isinstance(spec, dict):
        return []
    if kind == "agent":
        refs = spec.get("workflow_tools")
        return [
            (r["workflow_id"], r["version"] if isinstance(r.get("version"), int) else None)
            for r in (refs if isinstance(refs, list) else [])
            if isinstance(r, dict) and isinstance(r.get("workflow_id"), str)
        ]
    try:
        parsed = WorkflowSpec.model_validate(spec)
    except ValueError:  # a draft that does not parse runs nothing
        return []
    return [(str(step.workflow_id), step.version) for step in sub_workflow_refs(parsed)]


class _Children:
    """The published workflows reached from specs, each read once per request."""

    def __init__(self, store: SecretUsageStore, tenant_id: str) -> None:
        self._store, self._tenant = store, tenant_id
        self._found: dict[tuple[str, int | None], PublishedWorkflow | None] = {}

    def reached(self, specs: Iterable[Any], kind: str) -> list[PublishedWorkflow]:
        todo = [ref for spec in specs for ref in _child_refs(spec, kind)]
        seen: dict[tuple[str, int], PublishedWorkflow] = {}
        while todo:
            ref = todo.pop(0)
            if ref not in self._found:
                self._found[ref] = self._store.published_workflow(self._tenant, *ref)
            child = self._found[ref]
            if child is None or (child.id, child.version) in seen:
                continue
            seen[(child.id, child.version)] = child
            todo += _child_refs(child.spec, "workflow")
        return sorted(seen.values(), key=lambda c: (c.name, c.id, c.version))


@dataclass
class _Use:
    """One resource that refers to one secret. `workflow_id`: the workflow whose read permission shows a trigger."""

    kind: str
    id: str
    name: str
    archived: bool = False
    draft: bool = False
    versions: list[int] = field(default_factory=list)
    latest_version: int | None = None
    direct: bool = True
    via: list[PublishedWorkflow] = field(default_factory=list)
    workflow_id: str | None = None


def _via(children: Iterable[PublishedWorkflow]) -> list[dict[str, Any]]:
    return [{"workflow_id": c.id, "name": c.name, "version": c.version} for c in children]


@dataclass(frozen=True)
class _Index:
    uses: dict[str, list[_Use]]
    incomplete: bool

    def unused(self, name: str) -> bool:
        return not self.incomplete and all(use.archived for use in self.uses.get(name, []))


class SecretUsageService(AccessBound):
    def __init__(
        self,
        db: Session,
        store: SecretUsageStore,
        secrets: SecretStore,
        connections: ConnectionStore,
        webhooks: WebhookStore,
        accounts: ConnectedAccountStore,
        keyring: Callable[[], Keyring | None] = platform_keyring,
        access: Access | None = None,
    ) -> None:
        self._access = access  # None: no caller to check
        self._db = db
        self._store = store
        self._secrets = secrets
        self._connections = connections
        self._webhooks = webhooks
        self._accounts = accounts
        self._keyring = keyring

    # -- where a secret is used ----------------------------------------------------------------------------------

    def of_secret(self, tenant_id: str, name: str) -> dict[str, Any]:
        """`{name, unused, incomplete, usages}`; `read` on the secret, NotFound when the tenant has none."""
        acl.require(self._access, "read", "secret", name)
        if all(row["name"] != name for row in self._secrets.names(tenant_id)):
            raise NotFound("secret not found", code="secret_not_found")
        return {"name": name, **self.summaries(tenant_id, [name])[name]}

    def all_uses(self, tenant_id: str, name: str) -> list[tuple[str, str, bool]]:
        """`(kind, id, archived)` of every use of `name`, sorted, whoever asks. For a caller that hashes or counts the uses
        and shows only what `facts` lets the person see; no right is checked here."""
        return sorted((use.kind, use.id, use.archived) for use in self._index(tenant_id).uses.get(name, []))

    def facts(self, tenant_id: str, name: str, *, check_read: bool = True) -> dict[str, Any]:
        """What a person needs before storing a value under `name`: `{name, exists, created_at, updated_at, used_by,
        incomplete}`. `used_by` is `[{kind, id, name, archived}]`, the agents, workflows, MCP servers, connections and
        other things that refer to `secret:<name>`, as the caller may read them (names only: never a value); empty
        for a name that is free. No NotFound for a free name: that is the answer. `check_read` False (a card that
        must say the secret exists whoever reads it) skips the right on the secret; what is listed is filtered
        the same."""
        if not is_secret_name(name):
            raise InvalidInput("secret name must match ^[a-z][a-z0-9_.-]{0,63}$", code="secret_name_invalid")
        meta = self._secrets.meta(tenant_id, name)
        if meta is None:
            return {"name": name, "exists": False, "created_at": None, "updated_at": None, "used_by": [],
                    "incomplete": False}
        if check_read:
            acl.require(self._access, "read", "secret", name)
        found = self.summaries(tenant_id, [name])[name]
        return {
            "name": name, "exists": True, "created_at": meta["created_at"].isoformat(),
            "updated_at": meta["updated_at"].isoformat(),
            "used_by": [{k: use[k] for k in ("kind", "id", "name", "archived")} for use in found["usages"]],
            "incomplete": found["incomplete"],
        }

    def summaries(self, tenant_id: str, names: Iterable[str]) -> dict[str, dict[str, Any]]:
        """`{name: {unused, incomplete, usages}}` for secrets the caller may already read."""
        index = self._index(tenant_id)
        shows = self._filter()
        return {
            name: {
                "unused": index.unused(name),
                "incomplete": index.incomplete,
                "usages": [view for use in index.uses.get(name, []) if (view := shows(use)) is not None],
            }
            for name in names
        }

    def _filter(self) -> Callable[[_Use], dict[str, Any] | None]:
        """A use as the caller may see it, None when it may not. One engine call per kind."""
        readable: dict[str, Any] = {}

        def reads(kind: str, resource_id: str) -> bool:
            if kind not in readable:
                readable[kind] = acl.visible(self._access, kind)
            return bool(acl.keep(readable[kind], [resource_id]))

        tenant: dict[str, bool] = {}

        def may(action: str) -> bool:
            if action not in tenant:
                tenant[action] = self._access is None or self._access.allowed(action, "tenant", None)
            return tenant[action]

        def view(use: _Use) -> dict[str, Any] | None:
            base = {"kind": use.kind, "id": use.id, "name": use.name, "archived": use.archived}
            if use.kind in ("agent", "workflow"):
                via = [c for c in use.via if reads("workflow", c.id)]
                if not reads(use.kind, use.id) or not (use.direct or via):
                    return None
                return {**base, "draft": use.draft, "versions": use.versions,
                        "latest_version": use.latest_version, "via": _via(via)}
            if use.kind == "mcp_server":
                return base if reads("mcp_server", use.id) else None
            if use.kind == "webhook_trigger":
                return {**base, "workflow_id": use.workflow_id} if reads("workflow", use.workflow_id or "") else None
            return base if may("read" if use.kind == "connection" else "manage_connections") else None

        return view

    def _index(self, tenant_id: str) -> _Index:
        """Every use of every secret of the tenant, whoever asks."""
        uses: dict[str, list[_Use]] = {}

        def add(name: str, use: _Use) -> None:
            uses.setdefault(name, []).append(use)

        children = _Children(self._store, tenant_id)
        for kind in ("agent", "workflow"):
            for definition in self._store.definitions(tenant_id, kind):
                for name, use in self._definition_uses(definition, children).items():
                    add(name, use)
        incomplete = self._server_uses(tenant_id, add)
        for connection in self._connections.list(tenant_id):
            for name in sorted({n for ref in connection.credential_refs.values() if (n := is_secret_ref(ref))}):
                add(name, _Use("connection", str(connection.id), connection.name))
        for trigger in self._webhooks.list_triggers(tenant_id, include_archived=True):
            for name in sorted({n for s in trigger["secrets"] if (n := is_secret_ref(s.get("ref")))}):
                add(name, _Use(
                    "webhook_trigger", str(trigger["id"]), trigger["name"], archived=trigger["status"] == "archived",
                    workflow_id=str(trigger["workflow_id"]),
                ))
        for client in self._accounts.list_clients(tenant_id):
            if name := is_secret_ref(client.client_secret_ref):
                add(name, _Use("oauth_client", client.provider, client.provider))
        return _Index(uses, incomplete)

    def _definition_uses(self, definition: StoredDefinition, children: _Children) -> dict[str, _Use]:
        found: dict[str, _Use] = {}

        def use(name: str) -> _Use:
            if name not in found:
                found[name] = _Use(
                    definition.kind, definition.id, definition.name, archived=definition.archived,
                    latest_version=definition.latest_version, direct=False,
                )
            return found[name]

        for name in spec_secrets(definition.draft, definition.kind):
            use(name).draft = True
            use(name).direct = True
        for version, spec in sorted(definition.versions.items()):
            for name in spec_secrets(spec, definition.kind):
                use(name).versions.append(version)
                use(name).direct = True
        current = [definition.draft, definition.versions.get(definition.latest_version or 0)]
        for child in children.reached(current, definition.kind):
            for name in spec_secrets(child.spec, "workflow"):
                use(name).via.append(child)
        return found

    def _server_uses(self, tenant_id: str, add: Callable[[str, _Use], None]) -> bool:
        """The MCP servers' environment and header references; True when some headers could not be read."""
        servers = dict(self._db.execute(
            select(McpServerModel.id, McpServerModel.name).where(McpServerModel.tenant_id == tenant_id)
        ).all())
        found: dict[str, set[str]] = {}
        for name, users in managed.servers_using(self._db, tenant_id).items():
            for user in users:
                found.setdefault(user["server_id"], set()).add(name)
        headers: dict[str, list[tuple[str, Any, str]]] = {}
        rows = self._db.execute(
            select(
                McpServerSecretModel.server_id, McpServerSecretModel.header_name, McpServerSecretModel.ciphertext,
                McpServerSecretModel.key_id,
            ).where(McpServerSecretModel.tenant_id == tenant_id, McpServerSecretModel.kind == "header")
        ).all()
        for row in rows:
            headers.setdefault(row.server_id, []).append((row.header_name, row.ciphertext, row.key_id))
        ring = self._keyring() if headers else None
        incomplete = False
        for server_id, sealed in headers.items():
            names = referenced_names(ring, tenant_id, server_id, sealed)
            if names is None:
                incomplete = True
            else:
                found.setdefault(server_id, set()).update(names)
        for server_id, names in sorted(found.items(), key=lambda item: servers.get(item[0], "")):
            for name in names:
                add(name, _Use("mcp_server", str(server_id), servers.get(server_id, str(server_id))))
        return incomplete

    # -- the secrets an agent or workflow uses -------------------------------------------------------------------

    def of_definition(self, tenant_id: str, kind: str, definition_id: str) -> dict[str, Any]:
        """`{secrets: [{name, exists, draft, published, latest_version, via}]}` for the draft and the latest version,
        for whoever may read the agent or workflow. `exists` is null for a secret the caller may not read; a workflow
        it may not read contributes nothing."""
        acl.require(self._access, "read", kind, definition_id)
        found = self._store.definitions(tenant_id, kind, definition_id)
        if not found:
            raise NotFound(_DEFINITION_NOT_FOUND[kind])
        definition = found[0]
        published = definition.versions.get(definition.latest_version or 0)
        drafted, live = spec_secrets(definition.draft, kind), spec_secrets(published, kind)
        reached = _Children(self._store, tenant_id).reached([definition.draft, published], kind)
        shown = set(acl.keep(acl.visible(self._access, "workflow"), [c.id for c in reached])) if reached else set()
        via: dict[str, list[PublishedWorkflow]] = {}
        for child in reached:
            if child.id in shown:
                for name in spec_secrets(child.spec, "workflow"):
                    via.setdefault(name, []).append(child)
        names = sorted(drafted | live | set(via))
        stored = {row["name"] for row in self._secrets.names(tenant_id)} if names else set()
        readable = set(acl.keep(acl.visible(self._access, "secret"), names)) if names else set()
        return {"secrets": [
            {
                "name": name, "exists": name in stored if name in readable else None, "draft": name in drafted,
                "published": name in live, "latest_version": definition.latest_version, "via": _via(via.get(name, [])),
            }
            for name in names
        ]}


__all__ = ["SecretUsageService", "platform_keyring", "spec_secrets"]
