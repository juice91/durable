"""Agent-bound grants (docs/iam.md, "Agent and workflow grants"): an admin authorises an agent or a workflow to use an
MCP server or a named secret. Pure data and the interface a grant-keeping policy engine adds; no web, database or
plug-in imports.

A grant is the stored tuple "agent/workflow S may use resource R". The platform asks the engine one question per run:
which servers, secrets and connections may S use (`used_by`), and stores the answer on the run as its start-time set.

A shared memory store is granted to an agent for reading, or for reading and writing (`UseGrant.access`). It is not part
of a run's start-time set: the worker asks `may_use` before every call, so a revoke acts at once."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from eap_iam.protocols import GROUP_POLICY, PolicyEngine
from eap_iam.registry import PluginContext, installed
from eap_iam.types import IamConfigError, ResourceRef

FEATURE_AGENT_GRANTS = "agent_grants"
USE_SUBJECT_KINDS: tuple[str, ...] = ("agent", "workflow")
MEMORY_STORE_KIND = "memory_store"
CONNECTION_KIND = "connection"  # a connection of Settings -> Connections; its secrets come with the grant
USE_RESOURCE_KINDS: tuple[str, ...] = ("mcp_server", "secret", MEMORY_STORE_KIND, CONNECTION_KIND)
ACCESS_USE = "use"  # an MCP server, a secret or a connection has one grant
ACCESS_READ = "read"  # a memory store: read
ACCESS_WRITE = "write"  # a memory store: read and write
MEMORY_ACCESS: tuple[str, ...] = (ACCESS_READ, ACCESS_WRITE)
ENFORCE_ENV = "EAP_AGENT_GRANTS_ENFORCE"
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})
OPENACCESS_POLICY = "openaccess"


@dataclass(frozen=True)
class UseGrant:
    """`subject` (an agent or a workflow) may use `resource` (an MCP server, a secret or a connection), or the agent `subject` may
    `read` or `write` (which includes reading) the memory store `resource`."""

    subject: ResourceRef
    resource: ResourceRef
    access: str = ACCESS_USE


@runtime_checkable
class AgentGrantEngine(PolicyEngine, Protocol):
    """A policy engine that stores agent-bound grants (features contains `agent_grants`). Raises `GrantError` for a
    malformed grant and `PolicyUnavailable` when the engine cannot answer."""

    async def grant_use(self, grant: UseGrant) -> None:
        """Store the grant. For a memory store it replaces the other access: an agent holds read or write."""
        ...

    async def revoke_use(self, grant: UseGrant) -> None:
        """Remove the subject's grant on the resource (a memory store: whichever access it holds)."""
        ...

    async def may_use(self, grant: UseGrant) -> bool:
        """Whether the grant holds now (one live check)."""
        ...

    async def used_by(self, subject: ResourceRef, kind: str, access: str | None = None) -> list[str]:
        """The ids of `kind` (`mcp_server`, `secret`, `memory_store`, `connection`) the subject may use. For a memory store, `access`
        is `read` (the default) or `write`."""
        ...

    async def grantees(self, resource: ResourceRef) -> list[ResourceRef]:
        """The agents and workflows granted `resource`."""
        ...


def grant_set_document(
    subject_kind: str, subject_id: str, subject_name: str, mcp_servers: Iterable[str], secrets: Iterable[str],
    unavailable: bool = False, connections: Iterable[str] = (),
) -> dict[str, Any]:
    """A run's start-time grant set as stored on the run (`runs.grant_set`): what its gates let it use. `connections`
    (ids) is a key only when there are some: a stored set without it allows no connection."""
    ids = sorted(set(connections))
    return {
        "enforced": True, "subject": {"kind": subject_kind, "id": subject_id, "name": subject_name},
        "mcp_servers": sorted(set(mcp_servers)), "secrets": sorted(set(secrets)), "unavailable": unavailable,
        **({"connections": ids} if ids else {}),
    }


def supports_grants(engine: object) -> bool:
    return FEATURE_AGENT_GRANTS in getattr(engine, "features", frozenset())


def enforcement_explicit(env: Mapping[str, str] | None = None) -> bool | None:
    """The operator's explicit answer (`EAP_AGENT_GRANTS_ENFORCE`): True for 1/true/yes/on, False for 0/false/no/off,
    None when unset or blank (the policy engine decides, see `enforcement_requested`)."""
    value = (dict(os.environ if env is None else env)).get(ENFORCE_ENV, "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def enforcement_requested(env: Mapping[str, str] | None = None) -> bool:
    """Whether grants are to be enforced. An explicit `EAP_AGENT_GRANTS_ENFORCE` wins. Unset follows the policy engine:
    on under every engine but `openaccess` (which keeps no grants; unset or `openaccess` is off), so a grant-keeping
    deployment is enforced by default and needs an explicit `0` to run open. The gates also need the engine to keep
    grants (`supports_grants`)."""
    env = dict(os.environ if env is None else env)
    explicit = enforcement_explicit(env)
    if explicit is not None:
        return explicit
    policy = env.get("EAP_IAM_POLICY", "").strip().lower()
    return bool(policy) and policy != OPENACCESS_POLICY


def enforcement_warning(env: Mapping[str, str] | None = None) -> str | None:
    """The start-up warning for the one unsafe choice: production, a grant-keeping policy and an explicit
    `EAP_AGENT_GRANTS_ENFORCE=0`. Names the setting and the risk; None otherwise."""
    env = dict(os.environ if env is None else env)
    policy = env.get("EAP_IAM_POLICY", "").strip().lower()
    if env.get("EAP_AUTH_MODE", "").strip().lower() != "production":
        return None
    if enforcement_explicit(env) is not False or not policy or policy == OPENACCESS_POLICY:
        return None
    return (
        f"{ENFORCE_ENV}=0 turns off agent and workflow grants although the policy engine {policy!r} keeps them: "
        "direct tool runs and runs without a grant set may use any tenant secret and send it to any host. "
        f"Unset {ENFORCE_ENV} to enforce them."
    )


def log_enforcement_warning(env: Mapping[str, str] | None = None) -> None:
    message = enforcement_warning(env)
    if message is not None:
        logging.getLogger(__name__).warning(message)


def enforcement_active(engine: object, env: Mapping[str, str] | None = None) -> bool:
    """Whether grants are enforced: the switch is on AND the selected engine keeps grants. With `openaccess` (or any
    engine without the feature) nothing is enforced, as before."""
    return enforcement_requested(env) and supports_grants(engine)


def load_policy(engine: object = None, env: Mapping[str, str] | None = None) -> PolicyEngine:
    """Build only the selected policy engine (for a process that is not the API, such as the worker or a CLI)."""
    env = dict(os.environ if env is None else env)
    name = env.get("EAP_IAM_POLICY", "").strip() or "openaccess"
    policy = installed(GROUP_POLICY, env)
    if name not in policy:
        raise IamConfigError(f"unknown policy engine {name!r}")
    return policy[name](PluginContext(engine=engine, env=env))
