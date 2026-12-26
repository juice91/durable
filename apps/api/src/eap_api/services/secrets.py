"""Tenant secrets (write-only values) and the keyring behind them."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session
from typing import Annotated

from eap_api.mcp_servers import managed
from eap_api.mcp_servers.models import McpRuntimeModel, McpServerModel
from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.errors import Conflict, InvalidInput, NotFound, Unavailable
from eap_api.services.mcp_runtime import McpRuntimeService
from eap_api.services.secret_usages import SecretUsageService
from eap_run_store.audit import AuditEntry, AuditStore
from eap_run_store.definition_errors import DefinitionInvalid
from eap_run_store.kb_sources import ConnectionStore
from eap_run_store.secrets import SecretStore
from eap_run_store.webhooks import WebhookStore
from eap_schemas.secrets import SECRET_VALUE_MAX_CHARS, is_secret_name, normalize_secret_tags
from eap_secrets import SecretsError, load_keyring

SECRET_NOT_FOUND = "secret_not_found"
SECRET_NAME_INVALID = "secret_name_invalid"
SECRET_IN_USE = "secret_in_use"
SECRET_NAME_TAKEN = "secret_name_taken"
SECRET_TAG_INVALID = "secret_tag_invalid"
ACTION_TAGS_CHANGE = "secret.tags_change"

log = logging.getLogger("eap_api.secrets")


def checked_tags(value: Any) -> list[str]:
    try:
        return normalize_secret_tags(value)
    except ValueError as exc:  # the message names a position, never the text
        raise InvalidInput(str(exc), code=SECRET_TAG_INVALID) from None


def _parse(model: type[BaseModel], payload: Any) -> Any:
    """The validated body. It is parsed here, not by FastAPI, so a validation error never echoes the input."""
    if not isinstance(payload, dict):
        raise DefinitionInvalid("body must be a JSON object")
    try:
        return model.model_validate(payload)
    except ValidationError as exc:  # locations and fixed messages only, never the input
        parts = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors(include_input=False, include_url=False)]
        raise DefinitionInvalid("; ".join(parts)) from None


def _name_taken() -> Conflict:
    # No name in the message: a person may have typed a value into the name field.
    return Conflict(
        "A secret with a chosen name already exists. Choose to reuse it, or pick another name.",
        code=SECRET_NAME_TAKEN)


class SecretPut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Annotated[str, Field(min_length=1, max_length=SECRET_VALUE_MAX_CHARS)]
    tags: Any = None  # None keeps the secret's tags; checked by normalize_secret_tags, never by pydantic (no echo)
    # True: store only when the name is free (409 `secret_name_taken` otherwise, nothing written). A client that showed
    # "new secret" sends it, so a secret created in the meantime is never replaced by a card that said it was new.
    create_only: bool = False


class SecretTagsPut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tags: Any


class SecretInUse(Conflict):
    """A managed MCP server, a webhook trigger or a connection refers to the secret; `servers` is
    `[{server_id, name}]`, `triggers` is `[{trigger_id, name}]` and `connections` is `[{connection_id, name}]`."""

    code = SECRET_IN_USE

    def __init__(
        self, servers: list[dict[str, Any]], triggers: list[dict[str, Any]] | None = None,
        connections: list[dict[str, Any]] | None = None,
    ) -> None:
        if servers:
            message = "secret is in use by a managed MCP server"
        elif triggers:
            message = "secret is in use by a webhook trigger"
        else:
            listed = ", ".join(f"connection `{c['name']}`" for c in connections or [])
            message = f"secret is in use by {listed}; take it out of those connections first"
        super().__init__(message, code=SECRET_IN_USE)
        self.servers = servers
        self.triggers = triggers or []
        self.connections = connections or []


def sealed_secret_store(engine: Engine) -> SecretStore:
    """The SecretStore on the engine and the platform keyring; Unavailable (503) when the key is unset."""
    try:
        ring = load_keyring()
    except SecretsError as exc:  # messages carry no key material
        raise Unavailable(str(exc), code="unavailable") from None
    return SecretStore(engine, ring)


class SecretService(AccessBound):
    """A secret is identified by its name (design 2.3). `read` is its metadata (never a value), `edit` replaces the
    value, `archive` deletes it; creating one is a tenant action (admin)."""

    def __init__(
        self,
        engine: Engine,
        db: Session,
        runtime: McpRuntimeService,
        webhooks: WebhookStore,
        keyed_store: Callable[[Engine], SecretStore] = sealed_secret_store,
        access: Access | None = None,
        audit: AuditStore | None = None,
        usages: SecretUsageService | None = None,
    ) -> None:
        self._audit = audit
        self._usages = usages
        self._access = access  # None: no caller to check
        self._engine = engine
        self._webhooks = webhooks
        self._db = db
        self._runtime = runtime
        self._keyed_store = keyed_store

    def put(self, tenant_id: str, user_id: str | None, name: str, payload: Any) -> dict[str, Any]:
        """Store or replace the secret, then restart the tenant's managed servers that refer to it. The value
        is parsed here, not by FastAPI, so a validation error never echoes it."""
        if not is_secret_name(name):
            raise InvalidInput("secret name must match ^[a-z][a-z0-9_.-]{0,63}$", code=SECRET_NAME_INVALID)
        body = _parse(SecretPut, payload)
        tags = None if body.tags is None else checked_tags(body.tags)
        exists = True
        if self._access is not None:
            exists = any(r["name"] == name for r in SecretStore(self._engine, None).names(tenant_id))
            if exists:
                self._access.require("edit", "secret", name)
            else:
                self._access.require("create", "secret", None)
        store = self._keyed_store(self._engine)
        if body.create_only:
            self._create_only(store, tenant_id, name, body.value, user_id, tags)
            before, after, exists = [], tags or [], False
        else:
            before, after = store.put(tenant_id, name, body.value, user_id, tags)
        if not exists:
            acl.register(self._access, "secret", name)  # before the response: the creator owns it
        self._record_tags(tenant_id, name, before, after)
        return {"restarted": self._restart_users(tenant_id, name)}

    def _create_only(
        self, store: SecretStore, tenant_id: str, name: str, value: str, user_id: str | None, tags: list[str] | None
    ) -> None:
        """Store a NEW secret in one transaction, or `secret_name_taken` (409) without touching the one there."""
        with self._engine.begin() as conn:
            if not store.add_in(conn, tenant_id, name, value, user_id or ""):
                raise _name_taken()
            if tags:
                store.set_tags_in(conn, tenant_id, [name], tags)

    def get(self, tenant_id: str, name: str) -> dict[str, Any]:
        """`{name, tags, created_at, updated_at}` of one secret (never a value). `read` on it; `secret_not_found` for a
        name this tenant has not stored (or one that is no name)."""
        acl.require(self._access, "read", "secret", name)
        meta = SecretStore(self._engine, None).meta(tenant_id, name) if is_secret_name(name) else None
        if meta is None:
            raise NotFound("secret not found", code=SECRET_NOT_FOUND)
        return {
            "name": name, "tags": meta["tags"], "created_at": meta["created_at"].isoformat(),
            "updated_at": meta["updated_at"].isoformat(),
        }

    def set_tags(self, tenant_id: str, name: str, payload: Any) -> dict[str, Any]:
        """Replace the secret's tags (`edit`). The value is not read and no server restarts."""
        acl.require(self._access, "edit", "secret", name)
        tags = checked_tags(_parse(SecretTagsPut, payload).tags)
        changed = SecretStore(self._engine, None).set_tags(tenant_id, name, tags)
        if changed is None:
            raise NotFound("secret not found", code=SECRET_NOT_FOUND)
        self._record_tags(tenant_id, name, *changed)
        return {"name": name, "tags": changed[1]}

    def _record_tags(self, tenant_id: str, name: str, before: list[str], after: list[str]) -> None:
        """The audit row of a tag change: the secret's name and the tags added and removed, nothing else."""
        if self._audit is None or self._access is None or before == after:
            return
        principal = self._access.principal
        detail = {
            "name": name,
            "added": " ".join(t for t in after if t not in before),
            "removed": " ".join(t for t in before if t not in after),
        }
        try:
            self._audit.record(AuditEntry(
                tenant_id=tenant_id, actor_kind=principal.kind, actor_subject=principal.subject,
                on_behalf_of=principal.on_behalf_of, action=ACTION_TAGS_CHANGE, outcome="success",
                resource_kind="secret", resource_id=name, detail={k: v for k, v in detail.items() if v},
            ))
        except Exception:  # noqa: BLE001 - the change is made; the row is best effort, like every audit write
            log.exception("audit_log write failed for %s", ACTION_TAGS_CHANGE)

    # -------------------------------------------------------------- new secrets written with something else (an import)

    def may_create(self) -> bool:
        """Whether the caller may store a new secret here (the tenant action, and the platform key is set)."""
        if self._access is not None and not self._access.allowed("create", "secret", None):
            return False
        try:
            self._keyed_store(self._engine)
        except Unavailable:
            return False
        return True

    def check_new(self, tenant_id: str, name: str) -> None:
        """Before anything is written: the caller may create secrets and the name is free."""
        acl.require(self._access, "create", "secret", None)
        self._keyed_store(self._engine)
        if any(r["name"] == name for r in SecretStore(self._engine, None).names(tenant_id)):
            raise _name_taken()

    def check_reuse(self, tenant_id: str, name: str) -> None:
        """The caller may let what they make use the stored secret `name`, whose value stays as it is."""
        acl.require(self._access, "grant_use", "secret", name)
        store = SecretStore(self._engine, None)
        if not any(r["name"] == name for r in store.names(tenant_id)) or store.reserved(tenant_id, [name]):
            raise NotFound("secret not found", code=SECRET_NOT_FOUND)

    def add_in(self, conn: Connection, tenant_id: str, user_id: str, name: str, value: str) -> None:
        """Store a new secret in the caller's transaction (after `check_new`); never replaces one."""
        if not self._keyed_store(self._engine).add_in(conn, tenant_id, name, value, user_id):
            raise _name_taken()

    def keep_in(self, conn: Connection, tenant_id: str, name: str) -> None:
        """A reused secret still exists when the caller's transaction commits."""
        if not SecretStore(self._engine, None).exists_in(conn, tenant_id, name):
            raise NotFound("secret not found", code=SECRET_NOT_FOUND)

    def tag_in(self, conn: Connection, tenant_id: str, names: list[str], tags: list[str]) -> None:
        """Give the secrets `add_in` stored these tags, in the same transaction."""
        SecretStore(self._engine, None).set_tags_in(conn, tenant_id, names, tags)

    def added(self, tenant_id: str, names: list[str], tags: Sequence[str] = ()) -> None:
        """After the transaction of `add_in` committed: the creator owns each, its `tags` are audited, and the managed
        servers that already refer to one restart to get it."""
        for name in names:
            acl.register(self._access, "secret", name)
            self._record_tags(tenant_id, name, [], sorted(tags))
            self._restart_users(tenant_id, name)

    def _restart_users(self, tenant_id: str, name: str) -> list[str]:
        """Restart the tenant's enabled managed servers that refer to `name` and have a pod (a stopped or
        pending one picks the new value up when it next starts). Returns the server ids restarted."""
        db = self._db
        restarted: list[str] = []
        for used in managed.servers_using(db, tenant_id).get(name, []):
            server = db.scalar(select(McpServerModel).where(
                McpServerModel.tenant_id == tenant_id, McpServerModel.id == used["server_id"]))
            row = db.scalar(select(McpRuntimeModel).where(
                McpRuntimeModel.tenant_id == tenant_id, McpRuntimeModel.server_id == used["server_id"]))
            if server is None or row is None or not server.enabled or row.state not in managed.RESTARTABLE:
                continue
            if self._runtime.restart_runtime(server, row):
                restarted.append(server.id)
        return restarted

    def _triggers_of(self, tenant_id: str, name: str) -> list[dict[str, Any]]:
        """The live webhook triggers that reference `secret:<name>`: a secret a trigger needs is not deleted from under it."""
        return self._webhooks.triggers_using_secret(tenant_id, name)

    def list(
        self, tenant_id: str, tags: Sequence[str] = (), *, with_usages: bool = False, unused_only: bool = False
    ) -> list[dict[str, Any]]:
        """The secrets the caller may read that carry all of `tags`. `with_usages` adds `unused`, `incomplete` and
        `usages` to each (computed once for the page); `unused_only` keeps the unused ones and adds them too."""
        wanted = checked_tags(list(tags))
        rows = SecretStore(self._engine, None).names(tenant_id, wanted)  # names never decrypt
        if self._access is not None:
            allowed = set(acl.keep(acl.visible(self._access, "secret"), [r["name"] for r in rows]))
            rows = [r for r in rows if r["name"] in allowed]
        used = managed.servers_using(self._db, tenant_id)
        items = [
            {"name": r["name"], "tags": r["tags"], "created_at": r["created_at"].isoformat(), "updated_at": r["updated_at"].isoformat(),
             "used_by": used.get(r["name"], [])}
            for r in rows
        ]
        if self._usages is None or not (with_usages or unused_only):
            return items
        found = self._usages.summaries(tenant_id, [item["name"] for item in items])
        items = [{**item, **found[item["name"]]} for item in items]
        return [item for item in items if item["unused"]] if unused_only else items

    def delete(self, tenant_id: str, name: str) -> None:
        acl.require(self._access, "archive", "secret", name)
        users = managed.servers_using(self._db, tenant_id).get(name, [])
        triggers = self._triggers_of(tenant_id, name)
        connections = [
            {"connection_id": c.id, "name": c.name}
            for c in ConnectionStore(self._engine).list(tenant_id)
            if f"secret:{name}" in c.credential_refs.values()
        ]
        if users or triggers or connections:
            raise SecretInUse(users, triggers, connections)
        if SecretStore(self._engine, None).reserved(tenant_id, [name]):
            raise Conflict("secret is the client secret of an OAuth client", code=SECRET_IN_USE)
        if not SecretStore(self._engine, None).delete(tenant_id, name):
            raise NotFound("secret not found", code=SECRET_NOT_FOUND)
        acl.unregister(self._access, "secret", name)
