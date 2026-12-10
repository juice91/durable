"""The operation registry: what a Bot may propose as a card (design: "Studio operations as cards", 4.2).

An entry is a few lines that describe an operation the platform already has and call the service method its route calls;
it never implements the operation a second time. Everything an entry does goes through an `OperationContext`, which
holds the `Access` of whoever the call is for (the proposer when a card is written, the approver when it is carried
out), so an entry cannot build a service without one and the policy engine decides as it does for that person's own
request.

    describe     the facts of a card, read through the services (the platform writes the card; the model writes only `why`)
    subject      everything the effect depends on, as JSON; its hash is checked again when the card is approved
    authorize    the approver's own right on the target, checked before anything is claimed
    execute      one call of an existing service, as the approver

An entry may be tier 3 and may take input from the approver (a masked value, a pick, a typed name, a file). A tier 3
entry must declare one `confirm_name` field, and the approval rules that guard both (rule 3, an interactive person; rule
7, the inputs match the card) are in `executor.py`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel

from eap_schemas.operations import MAX_INPUT_FIELDS, CardChange, CardTarget, InputField, Tier

from eap_api.services.access import Access

if TYPE_CHECKING:  # the services an entry reaches, for the readers of an entry
    from eap_api.services.agent_grants import AgentGrantService
    from eap_api.services.agents import AgentService
    from eap_api.services.architect import ArchitectService
    from eap_api.services.knowledge import KnowledgeService
    from eap_api.services.mcp_servers import McpServerService
    from eap_api.services.operations.files import AttachmentBytes
    from eap_api.services.run_cancel import RunCancelService
    from eap_api.services.secret_usages import SecretUsageService
    from eap_api.services.secrets import SecretService
    from eap_api.services.webhook_triggers import WebhookTriggerService
    from eap_api.services.workflows import WorkflowService

Right = tuple[str, str, str | None]  # action, kind, id


class NeedsStudio(Exception):
    """The operation is for a person in Studio, not for a card (it is refused at `assess` with this link)."""

    def __init__(self, link: str | None, message: str = "This change is made by a person in Studio.") -> None:
        super().__init__(message)
        self.link = link
        self.message = message


class UnknownOperation(Exception):
    pass


@dataclass(frozen=True)
class Outcome:
    status: Literal["succeeded", "failed"]
    code: str | None
    message: str | None
    ids: dict[str, str | int] = field(default_factory=dict)


@dataclass(frozen=True)
class Facts:
    """What `describe` returns: the card without what the platform adds (who asked, the reason, the expiry, the tier
    unless the operation raises it)."""

    title: str
    target: CardTarget
    undo: str
    changes: tuple[CardChange, ...] = ()
    changes_truncated: bool = False
    effects: tuple[str, ...] = ()
    grants: dict[str, Any] | None = None
    widens: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    # Input fields only this card has (one `secret` per variable a package declares secret, one `choice` per header):
    # added to the operation's own `inputs` when the card is built.
    inputs: tuple[InputField, ...] = ()
    tier: int | None = None  # may raise the operation's base tier, never lower it


class Services:
    """Lazy service factories, each built with the context's `Access`. A factory is `Callable[[Access], service]`."""

    def __init__(self, access: Access | None, factories: Mapping[str, Callable[[Access], Any]]) -> None:
        self.access = access
        self._factories = dict(factories)
        self._built: dict[str, Any] = {}

    def _get(self, name: str) -> Any:
        if name not in self._built:
            if name not in self._factories:
                raise RuntimeError(f"no {name} service is wired into this context")
            self._built[name] = self._factories[name](self.access)  # type: ignore[arg-type]
        return self._built[name]

    def agents(self) -> AgentService:
        return self._get("agents")

    def workflows(self) -> WorkflowService:
        return self._get("workflows")

    def architect(self) -> ArchitectService:
        return self._get("architect")

    def run_cancel(self) -> RunCancelService:
        return self._get("run_cancel")

    def grants(self) -> AgentGrantService:
        return self._get("grants")

    def webhook_triggers(self) -> WebhookTriggerService:
        return self._get("webhook_triggers")

    def knowledge(self) -> KnowledgeService:
        return self._get("knowledge")

    def files(self) -> AttachmentBytes:
        return self._get("files")

    def mcp_servers(self) -> McpServerService:
        return self._get("mcp_servers")

    def secrets(self) -> SecretService:
        return self._get("secrets")

    def secret_usages(self) -> SecretUsageService:
        return self._get("secret_usages")


@dataclass(frozen=True)
class OperationContext:
    access: Access
    tenant_id: str
    services: Services
    run_id: str | None = None  # the Bot's run: the one that proposed the card, and the one an approval wakes
    agent_id: str | None = None  # the Bot's agent: an operation never targets the agent that proposes it
    # What the card depended on, as `subject` computed when the approval was checked (None while a card is written): an
    # entry that must hold its change to exactly that (a publish binds to the draft it showed) reads it in `execute`.
    subject: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.services.access is not self.access:
            raise ValueError("the services of a context are built with the context's own access")


class Operation(Protocol):
    id: str
    tier: Tier
    summary: str
    args: type[BaseModel]
    inputs: tuple[InputField, ...]
    self_only: bool

    def describe(self, ctx: OperationContext, args: Any) -> Facts: ...

    def subject(self, ctx: OperationContext, args: Any) -> dict[str, Any]: ...

    def authorize(self, ctx: OperationContext, args: Any) -> None: ...

    def execute(self, ctx: OperationContext, actor: str, args: Any, inputs: Mapping[str, Any]) -> Outcome: ...

    # Optional: `validate_input(ctx, field: InputField, value: str) -> None`, raising a `ServiceError` or `DefinitionError`
    # with words that never repeat the value. Called for `file` fields and `choice` fields with a `source`, as the
    # approver (`ctx` holds their `Access`), before anything is claimed; an entry with such a field must have it. A
    # `secret` field calls it too when the entry has it (a shape of value the entry refuses); one without it takes any.


@dataclass(frozen=True)
class OperationInfo:
    id: str
    tier: int
    summary: str
    args_schema: dict[str, Any]


class Registry:
    def __init__(self) -> None:
        self._ops: dict[str, Operation] = {}

    def register(self, op: Operation) -> None:
        if op.id in self._ops:
            raise ValueError(f"operation {op.id} is already registered")
        names = [field.name for field in op.inputs]
        if len(names) > MAX_INPUT_FIELDS:
            raise ValueError(f"operation {op.id}: at most {MAX_INPUT_FIELDS} input fields")
        if len(set(names)) != len(names):
            raise ValueError(f"operation {op.id}: an input field is listed twice")
        confirms = [field for field in op.inputs if field.kind == "confirm_name"]
        if op.tier == 3 and len(confirms) != 1:
            raise ValueError(f"operation {op.id}: a tier 3 operation declares exactly one confirm_name field")
        self._ops[op.id] = op

    def get(self, op_id: str) -> Operation | None:
        return self._ops.get(op_id)

    def ids(self) -> list[str]:
        return sorted(self._ops)

    def find(self, query: str | None, allow: Sequence[str] | None) -> list[OperationInfo]:
        """The operations a run may propose. By default tiers 1 and 2; `allow` (the agent's `operations.allow`, names or
        `prefix.*` patterns) narrows that, and a tier 3 operation is offered only when named exactly."""
        words = [w for w in (query or "").lower().split() if w]
        found: list[OperationInfo] = []
        for op_id in self.ids():
            op = self._ops[op_id]
            if allow is None:
                offered = op.tier <= 2
            else:
                offered = any(fnmatchcase(op_id, pattern) and (op.tier <= 2 or pattern == op_id) for pattern in allow)
            haystack = f"{op_id} {op.summary}".lower()
            if offered and all(w in haystack for w in words):
                found.append(OperationInfo(op_id, op.tier, op.summary, op.args.model_json_schema()))
        return found


OPERATIONS = Registry()
