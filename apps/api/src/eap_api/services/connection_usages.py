"""Who uses a connection: the knowledge-base sources on it, and the agents and workflows that can run now and name it
(`eap_api.services.live_definitions`). A draft, and a version nothing can start, do not count. Read once for all of a
tenant's connections; no right is checked here."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from eap_api.services.live_definitions import live_definitions
from eap_run_store.external_access import ExternalAccessStore
from eap_run_store.kb_sources import ConnectionStore, SourceStore
from eap_run_store.secret_usages import SecretUsageStore
from eap_run_store.webhooks import WebhookStore
from eap_schemas.permissions import grant_uses


@dataclass(frozen=True)
class ConnectionUser:
    kind: str  # "agent" | "workflow" | "knowledge_source"
    id: str
    name: str
    read_as: tuple[str, str]  # the resource whose `read` shows this user

    def view(self) -> dict[str, str]:
        return {"kind": self.kind, "id": self.id, "name": self.name}


class ConnectionUsages:
    def __init__(
        self,
        connections: ConnectionStore,
        definitions: SecretUsageStore,
        sources: SourceStore,
        webhooks: WebhookStore,
        exports: ExternalAccessStore,
    ) -> None:
        self._connections = connections
        self._definitions = definitions
        self._sources = sources
        self._webhooks = webhooks
        self._exports = exports

    def of(self, tenant_id: str) -> dict[str, list[dict]]:
        """connection id -> `[{kind, id, name}]` of what uses it."""
        return {cid: [u.view() for u in users] for cid, users in self.users(tenant_id).items()}

    def users(self, tenant_id: str) -> dict[str, list[ConnectionUser]]:
        ids = {c.name: c.id for c in self._connections.list(tenant_id)}
        found: dict[str, dict[tuple[str, str], ConnectionUser]] = {}
        if not ids:
            return {}
        for definition in live_definitions(self._definitions, tenant_id, self._pins(tenant_id)):
            for name in grant_uses(definition.spec, definition.kind).connections:  # type: ignore[arg-type]
                if name in ids:
                    user = ConnectionUser(
                        definition.kind, definition.id, definition.name, (definition.kind, definition.id))
                    found.setdefault(ids[name], {})[(user.kind, user.id)] = user
        for source in self._sources.list_for_tenant(tenant_id):
            user = ConnectionUser(
                "knowledge_source", source.id, source.name, ("knowledge_base", source.knowledge_base_id))
            found.setdefault(source.connection_id, {})[(user.kind, user.id)] = user
        return {
            cid: sorted(users.values(), key=lambda u: (u.kind, u.name, u.id)) for cid, users in found.items()
        }

    def _pins(self, tenant_id: str) -> Iterator[tuple[str, str, int]]:
        """The workflow versions a stored setting starts: a webhook trigger that is not archived, an MCP or A2A export.
        A disabled one counts, it can be switched on again."""
        for starter in (*self._webhooks.list_triggers(tenant_id), *self._exports.list_exports(tenant_id)):
            if starter["workflow_version"] is not None:  # None: the latest, live already
                yield "workflow", str(starter["workflow_id"]), starter["workflow_version"]
