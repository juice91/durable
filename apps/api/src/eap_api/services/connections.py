"""Service connections: a named way to reach one outside service, used by knowledge-base sources, workflow steps and
agents. A connection holds `credential_refs` (logical name -> `secret:<name>`), never a value; a check or a test
resolves the references inside the call and answers a stable code, never a token, a provider body or an exception
text. A value typed for a test goes to the service in that one request and nowhere else.

What a service takes and where a credential may be sent is `eap_connections`' to say."""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Callable
from urllib.parse import urlsplit

import anyio
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.engine import Engine

from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.connection_usages import ConnectionUsages, ConnectionUser
from eap_api.services.errors import Conflict, InvalidInput, NotFound
from eap_api.services.kb_sources import adapter_view
from eap_api.services.revision_conflict import stale_revision
from eap_connections import (
    CUSTOM,
    MODES,
    STEP_MODES,
    ConnectionConfigError,
    Target,
    credential_keys,
    definitions,
    resolve_target,
)
from eap_kb_sources.check import check_connection, check_timeout_seconds, load_providers, probe
from eap_kb_sources.errors import CONNECTION_NOT_FOUND, SECRET_MISSING, SourceError
from eap_kb_sources.registry import list_adapters
from eap_run_store.kb_sources import (
    Connection,
    ConnectionInUse,
    ConnectionNameConflict,
    ConnectionStore,
)
from eap_run_store.revisions import RevisionMismatch
from eap_run_store.secrets import SecretStore
from eap_schemas.secrets import is_secret_ref
from eap_secrets.outbound import OutboundPolicy


# A body with neither a kind nor a service that says one (today's clients always send a kind).
DEFAULT_KIND = "oauth2_client_credentials"
# What a step-mode connection's `config` may hold (eap_connections.resolve_target reads the last three).
STEP_CONFIG_KEYS = frozenset({"provider", "auth", "allowed_hosts", "test"})
_FIELD_TITLES = {"client_id": "Client ID", "client_secret": "Client secret", "token": "API token", "password": "Password"}


class ConnectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=100)]
    service: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    kind: str | None = None
    base_url: Annotated[str, Field(max_length=500)] | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    credential_refs: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class ConnectionTest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service: Annotated[str, Field(min_length=1, max_length=100)]
    kind: str
    base_url: Annotated[str, Field(max_length=500)] | None = None
    config: dict[str, Any] = Field(default_factory=dict)
    credential_refs: dict[str, Any] = Field(default_factory=dict)
    values: dict[str, Any] = Field(default_factory=dict)


class ConnectionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    base_url: Annotated[str, Field(max_length=500)] | None = None
    config: dict[str, Any] | None = None
    credential_refs: dict[str, Any] | None = None
    enabled: bool | None = None


def view(c: Connection) -> dict[str, Any]:
    checked = c.last_checked_at
    return {
        "id": c.id, "name": c.name, "kind": c.kind, "base_url": c.base_url, "config": c.config,
        "credential_refs": c.credential_refs, "enabled": c.enabled, "service": c.service,
        "last_used_at": c.last_used_at.isoformat() if c.last_used_at is not None else None,
        "last_checked_at": checked.isoformat() if checked is not None else None,
        "last_status": c.last_status, "last_error_code": c.last_error_code,
        "created_at": c.created_at.isoformat(), "updated_at": c.updated_at.isoformat(), "revision": c.revision,
    }


def _invalid(code: str, detail: str) -> InvalidInput:
    return InvalidInput(detail, code=code)


def parse_body(payload: Any, model: type[BaseModel]) -> Any:
    """The validated model, or an InvalidInput built from locations and fixed messages (never the input)."""
    if not isinstance(payload, dict):
        raise _invalid("invalid_request", "body must be a JSON object")
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        parts = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors(include_input=False, include_url=False)]
        raise _invalid("invalid_request", "; ".join(parts)) from None


def parse_uuid(value: str) -> str | None:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def _check_refs(refs: dict[str, Any] | None) -> None:
    if refs is None:
        return
    for key, ref in refs.items():
        if not isinstance(key, str) or not key or is_secret_ref(ref) is None:
            raise _invalid("secret_ref_required", "credential_refs maps logical names to 'secret:<name>' references")


def _check_url(base_url: str | None) -> None:
    if base_url is None:
        return
    parts = urlsplit(base_url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise _invalid("invalid_request", "base_url must be an https URL without credentials")


def _check_provider(config: dict[str, Any] | None) -> None:
    if config is None:
        return
    provider = config.get("provider")
    if not isinstance(provider, str) or not provider:
        raise _invalid("invalid_request", "config.provider is required")


def _source_providers() -> dict[str, dict[str, Any]]:
    """provider -> the display data of its knowledge-base source adapter."""
    load_providers()
    found: dict[str, dict[str, Any]] = {}
    for info in list_adapters():
        found.setdefault(info.provider, adapter_view(info))
    return found


def _field(key: str, *, required: bool, title: str | None = None, help: str | None = None) -> dict[str, Any]:
    return {"key": key, "title": title or _FIELD_TITLES.get(key, key), "required": required, "help": help}


def service_views() -> list[dict[str, Any]]:
    """The services a connection can be for: shipped definitions, source providers without one, then `custom`."""
    items = []
    for d in definitions().values():
        kind = d.auth.mode
        items.append({
            "id": d.id, "title": d.title, "kind": kind, "base_url": d.base_url, "own_base_url": d.own_base_url,
            "fields": [_field(k, required=f.required, title=f.title, help=f.help) for k, f in d.fields.items()],
            "settings": ["username"] if kind == "basic" and getattr(d.auth, "username", None) is None else [],
            "usable_in_steps": kind in STEP_MODES,
        })
    for provider, source in sorted(_source_providers().items()):
        if provider in definitions():
            continue
        kind = source["connection_kind"]
        if kind in STEP_MODES:
            keys, settings = credential_keys(kind), ["username"] if kind == "basic" else []
        else:
            keys, settings = ("client_id", "client_secret"), ["token_url"]
        items.append({
            "id": provider, "title": source["display_name"], "kind": kind, "base_url": source["base_url"],
            "own_base_url": True, "fields": [_field(k, required=k != "token") for k in keys], "settings": settings,
            "usable_in_steps": kind in STEP_MODES,
        })
    items.append({
        "id": CUSTOM, "title": "Custom service", "kind": None, "base_url": None, "own_base_url": True, "fields": [],
        "settings": [], "usable_in_steps": True,
    })
    return items


def _known_service(service: str) -> None:
    if service != CUSTOM and service not in definitions() and service not in _source_providers():
        raise _invalid("invalid_request", "unknown service")


def _config_for(config: dict[str, Any], service: str) -> dict[str, Any]:
    """`config` with `provider` naming the service (what picks a source adapter)."""
    if "provider" not in config:
        return {**config, "provider": service}
    if config["provider"] != service:
        raise _invalid("invalid_request", "config.provider differs from the connection's service")
    return config


def validate_target(
    service: str, kind: str, base_url: str | None, config: dict[str, Any], present: set[str]
) -> tuple[str | None, Target | None]:
    """Refuse what could not be used later. `present`: the credential keys that are given. Answers the base URL to
    keep and, for a mode a step can use, the target. A mode only a source adapter can use is left to that adapter."""
    if kind not in MODES:
        raise _invalid("invalid_request", "unknown connection kind")
    definition = definitions().get(service)
    if definition is not None and kind != definition.auth.mode:
        raise _invalid("invalid_request", "kind differs from the service's")
    if kind not in STEP_MODES:
        if service == CUSTOM:
            raise _invalid("connection_mode_unsupported", "a custom service cannot use this kind of connection")
        return base_url, None
    source = None if definition is not None else _source_providers().get(service)
    keys = credential_keys(kind)
    if definition is not None:
        required = [k for k in keys if k not in definition.fields or definition.fields[k].required]
    elif source is not None and kind == "api_token":
        required = []  # a provider read without credentials, as its adapter allows
    else:
        required = list(keys)
    for key in required:
        if key not in present:
            raise _invalid("invalid_request", f"a credential is missing: {key}")
    if not present <= set(keys):
        takes = f"only the '{keys[0]}' reference" if keys else "no reference"
        raise _invalid("invalid_request", f"a connection of kind {kind} takes {takes}")
    if not config.keys() <= STEP_CONFIG_KEYS:
        raise _invalid("invalid_request", "config takes only provider, auth, allowed_hosts and test")
    if base_url is None and source is not None:
        base_url = source["base_url"]  # a step reads the row, not the adapter
    try:
        return base_url, resolve_target(service, kind, base_url, config)
    except ConnectionConfigError as exc:
        raise _invalid(exc.code, str(exc)) from None


def _in_use(users: list[ConnectionUser]) -> Conflict:
    return Conflict(
        "the connection is in use", code="connection_in_use", details=[u.view() for u in users] or None)


def _not_found() -> NotFound:
    return NotFound("connection not found", code=CONNECTION_NOT_FOUND)


def _name_conflict() -> Conflict:
    return Conflict("a connection with this name exists", code="connection_name_conflict")


class ConnectionService(AccessBound):
    """Connections are tenant configuration. Anyone who can read the tenant lists them (names and references, never a
    value); creating, changing, deleting, testing or checking one is the tenant's `manage_connections` (admin, as for
    secrets)."""

    def __init__(
        self, engine: Engine, secret_store: Callable[[Engine], SecretStore], usages: ConnectionUsages,
        access: Access | None = None, reserved_secrets: Callable[[str, list[str]], set[str]] | None = None,
        policy: Callable[[], OutboundPolicy] = OutboundPolicy.from_env,
    ) -> None:
        self._usages = usages
        self._policy = policy
        # Which of some secret names the platform keeps for itself (SecretStore.reserved; names only, no key).
        self._reserved = reserved_secrets or (lambda tenant_id, names: SecretStore(engine, None).reserved(tenant_id, names))
        self._access = access  # None: no caller to check
        self._engine = engine
        self._store = ConnectionStore(engine)
        self._secret_store = secret_store  # raises Unavailable while the platform key is unset

    def _check_reserved(self, tenant_id: str, refs: dict[str, Any] | None) -> None:
        names = [is_secret_ref(ref) for ref in (refs or {}).values()]
        if self._reserved(tenant_id, [n for n in names if n]):
            raise _invalid("secret_reserved", "a referenced secret is the client secret of an OAuth client")

    def services(self) -> dict[str, Any]:
        acl.require(self._access, "read", "tenant", None)
        return {"items": service_views()}

    def create(self, tenant_id: str, payload: Any) -> dict[str, Any]:
        acl.require(self._access, "manage_connections", "tenant", None)
        body = parse_body(payload, ConnectionCreate)
        _check_refs(body.credential_refs)
        self._check_reserved(tenant_id, body.credential_refs)
        _check_url(body.base_url)
        if body.service is None:
            _check_provider(body.config)
            service, config = body.config["provider"], body.config  # as 0073 filled it for the rows it found
        else:
            _known_service(body.service)
            service, config = body.service, _config_for(body.config, body.service)
        kind = body.kind
        if kind is None:
            if (definition := definitions().get(service)) is not None:
                kind = definition.auth.mode
            elif body.service is not None and (source := _source_providers().get(service)) is not None:
                kind = source["connection_kind"]
            elif body.service is not None:
                raise _invalid("invalid_request", "kind is required")
            else:
                kind = DEFAULT_KIND
        base_url, _ = validate_target(service, kind, body.base_url, config, set(body.credential_refs))
        try:
            made = self._store.create(
                tenant_id, name=body.name, kind=kind, base_url=base_url, config=config,
                credential_refs=body.credential_refs, enabled=body.enabled, service=service,
            )
        except ConnectionNameConflict:
            raise _name_conflict() from None
        return view(made)

    def list(self, tenant_id: str, *, usages: bool = False) -> dict[str, Any]:
        acl.require(self._access, "read", "tenant", None)
        items = [view(c) for c in self._store.list(tenant_id)]
        if usages:
            self._add_usages(tenant_id, items)
        return {"items": items}

    def _add_usages(self, tenant_id: str, items: list[dict[str, Any]]) -> None:
        """`used_by`: the users the caller may read. `unused` is the tenant's truth, seen by the caller or not."""
        found = self._usages.users(tenant_id)
        everyone = [u for users in found.values() for u in users]
        shown: set[tuple[str, str]] = set()
        for kind in {u.read_as[0] for u in everyone}:
            ids = sorted({u.read_as[1] for u in everyone if u.read_as[0] == kind})
            shown |= {(kind, i) for i in acl.keep(acl.visible(self._access, kind), ids)}
        for item in items:
            users = found.get(item["id"], [])
            item["used_by"] = [u.view() for u in users if u.read_as in shown]
            item["unused"] = not users

    def get(self, tenant_id: str, connection_id: str) -> dict[str, Any]:
        acl.require(self._access, "read", "tenant", None)
        return view(self._row(tenant_id, connection_id))

    def _row(self, tenant_id: str, connection_id: str) -> Connection:
        cid = parse_uuid(connection_id)
        found = self._store.get(tenant_id, cid) if cid else None
        if found is None:
            raise _not_found()
        return found

    def update(self, tenant_id: str, connection_id: str, payload: Any, expected_revision: int | None) -> dict[str, Any]:
        """Change a connection. A stale `expected_revision` is a Conflict (412) carrying the current one. What calls
        would change (config, base_url, credential_refs) is validated as a create is; a connection in use keeps its
        name, and no connection changes its service."""
        acl.require(self._access, "manage_connections", "tenant", None)
        body = parse_body(payload, ConnectionPatch)
        current = self._row(tenant_id, connection_id)
        cid = current.id
        _check_refs(body.credential_refs)
        self._check_reserved(tenant_id, body.credential_refs)
        _check_url(body.base_url)

        def stale() -> Conflict:
            found = self._store.get(tenant_id, cid)
            return stale_revision(expected_revision, *((view(found), found.revision) if found is not None else ({}, 0)))

        if expected_revision is not None and current.revision != expected_revision:
            raise stale()
        config = None if body.config is None else _config_for(body.config, current.service)
        base_url = body.base_url
        changed_target = (
            (base_url is not None and base_url != current.base_url)
            or (config is not None and config != current.config)
            or (body.credential_refs is not None and body.credential_refs != current.credential_refs)
        )
        if changed_target:
            refs = current.credential_refs if body.credential_refs is None else body.credential_refs
            kept, _ = validate_target(
                current.service, current.kind, base_url or current.base_url,
                current.config if config is None else config, set(refs),
            )
            if current.base_url is None:
                base_url = kept
        if body.name is not None and body.name != current.name:
            if users := self._usages.users(tenant_id).get(cid):
                raise _in_use(users)
        try:
            changed = self._store.update(
                tenant_id, cid, name=body.name, base_url=base_url, config=config,
                credential_refs=body.credential_refs, enabled=body.enabled, expected_revision=expected_revision,
            )
        except RevisionMismatch:
            raise stale() from None
        except ConnectionNameConflict:
            raise _name_conflict() from None
        if changed is None:
            raise _not_found()
        return view(changed)

    def delete(self, tenant_id: str, connection_id: str) -> None:
        acl.require(self._access, "manage_connections", "tenant", None)
        cid = self._row(tenant_id, connection_id).id
        if users := self._usages.users(tenant_id).get(cid):
            raise _in_use(users)
        try:
            removed = self._store.delete(tenant_id, cid)
        except ConnectionInUse:  # a source made since the look above
            raise _in_use([]) from None
        if not removed:
            raise _not_found()
        acl.unregister(self._access, "connection", cid)  # its grants go with it

    async def test(self, tenant_id: str, payload: Any) -> dict[str, Any]:
        """Try an unsaved connection: `{ok, status, error_code}`. `values` are typed credentials, used for this one
        request and kept nowhere; `credential_refs` are read from the secret store. Nothing is stored."""
        prepared = await anyio.to_thread.run_sync(self._prepare_test, tenant_id, payload)
        if isinstance(prepared, str):
            return {"ok": False, "status": None, "error_code": prepared}
        target, credentials = prepared
        result = await probe(target, credentials, self._policy(), check_timeout_seconds())
        return {"ok": result.ok, "status": result.status, "error_code": result.error_code}

    def _prepare_test(self, tenant_id: str, payload: Any) -> tuple[Target, dict[str, str]] | str:
        """The target and the credentials, or the code of a referenced secret that is not there."""
        acl.require(self._access, "manage_connections", "tenant", None)
        body = parse_body(payload, ConnectionTest)
        _known_service(body.service)
        config = _config_for(body.config, body.service)
        if body.kind not in MODES:
            raise _invalid("invalid_request", "unknown connection kind")
        if body.kind not in STEP_MODES:
            raise _invalid("connection_mode_unsupported", "this kind of connection is tested after it is saved")
        _check_refs(body.credential_refs)
        self._check_reserved(tenant_id, body.credential_refs)
        _check_url(body.base_url)
        keys = credential_keys(body.kind)
        if not set(body.values) <= set(keys) or not all(isinstance(v, str) for v in body.values.values()):
            raise _invalid("invalid_request", "values takes a text for each credential of the kind, nothing else")
        if set(body.values) & set(body.credential_refs):
            raise _invalid("invalid_request", "give each credential either as a value or as a reference")
        _, target = validate_target(
            body.service, body.kind, body.base_url, config, set(body.values) | set(body.credential_refs))
        assert target is not None  # a step mode
        credentials = dict(body.values)
        if body.credential_refs:
            store = self._secret_store(self._engine)
            for key, ref in body.credential_refs.items():
                value = store.resolve(tenant_id, is_secret_ref(ref))
                if value is None:
                    return SECRET_MISSING
                credentials[key] = value
        return target, credentials

    async def check(self, tenant_id: str, connection_id: str) -> dict[str, Any]:
        """Check a connection against its provider or its test request: `{ok, checked_at, error_code, status}`."""
        await anyio.to_thread.run_sync(acl.require, self._access, "manage_connections", "tenant", None)
        cid = parse_uuid(connection_id)
        if cid is None:
            raise _not_found()
        secrets = self._secret_store(self._engine)
        try:
            return await check_connection(self._engine, tenant_id, cid, secrets, policy=self._policy())
        except SourceError as exc:
            if exc.code == CONNECTION_NOT_FOUND:
                raise _not_found() from None
            raise
