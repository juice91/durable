"""`mcp_server.connect` and `mcp_server.install` (tier 3): the two ways a Bot may propose a new MCP server (design: "Studio
operations as cards", phase 2).

A server is something the platform calls and, for a managed one, runs, so both cards are tier 3: the person types the server's
name to confirm, and only an interactive person the run acts for may approve (rule 3). What a server is given to authenticate
with never passes through the Bot or the card: the person picks a stored secret for each header of a connected server, and types
each secret variable of an installed package into a masked field. A value the model puts in the arguments for such a
variable is refused when the card is written (`secret_value_refused`). Both are carried out by `McpServerService` as the
approver, with its own checks."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from eap_api.services.errors import Conflict, InvalidInput, NotFound, ServiceError
from eap_api.ports import DefinitionError
from eap_api.services.mcp_servers import NAME_PATTERN, McpServerService, validate_headers
from eap_api.services.operations.card import bounded_name, masked_value, studio_target
from eap_api.services.operations.executor import ChangedSinceCard
from eap_api.services.operations.registry import Facts, OperationContext, Outcome
from eap_schemas.operations import MAX_INPUT_FIELDS, InputField
from eap_schemas.secrets import SECRET_NAME_PATTERN, SECRET_REF_PREFIX

NAME_TAKEN = "name_taken"
SECRET_VALUE_REFUSED = "secret_value_refused"
TOO_MANY_INPUTS = "too_many_inputs"
UNSUPPORTED_VARIABLE = "variable_name_unsupported"
# The confirm field is one of the card's inputs; the rest are one per header or per secret variable.
MAX_SLOTS = MAX_INPUT_FIELDS - 1
MAX_SHOWN_VARIABLES = 12

_CONFIRM = InputField(name="confirm", kind="confirm_name", label="Type the server's name to confirm")
# The name of a header the person picks a secret for is part of an input field's name, so it is a plain token.
_INPUT_VARIABLE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,90}$")


class HeaderSlot(BaseModel):
    """A header the server takes, whose value is a stored secret the person picks when they approve."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]
    scheme: Literal["", "Bearer", "Basic", "Token", "ApiKey"] = ""

    @property
    def field(self) -> str:
        return f"header.{self.name.lower()}"


def _checked_slots(slots: tuple[HeaderSlot, ...]) -> tuple[HeaderSlot, ...]:
    """Every header is a legal one (not a header the MCP client sets itself) and named once, whatever its case."""
    if slots:
        validate_headers({slot.name: SECRET_REF_PREFIX + "pending" for slot in slots})
    return slots


def _slot_fields(slots: tuple[HeaderSlot, ...]) -> tuple[InputField, ...]:
    return tuple(
        InputField(name=slot.field, kind="choice", source="secrets", label=f"Secret for header {slot.name}")
        for slot in slots
    )


def _header_values(slots: tuple[HeaderSlot, ...], inputs: Mapping[str, Any]) -> dict[str, str]:
    """`{header: "<scheme> secret:<picked name>"}`: only references go to the service."""
    return {slot.name: f"{slot.scheme} {SECRET_REF_PREFIX}{inputs[slot.field]}".strip() for slot in slots}


def _slots_words(slots: tuple[HeaderSlot, ...]) -> str:
    return ", ".join(f"'{slot.name}'" for slot in slots)


class _Slotted(BaseModel):
    @model_validator(mode="after")
    def _slots_are_one_each(self) -> _Slotted:
        slots: tuple[HeaderSlot, ...] = getattr(self, "headers", ())
        if len({slot.name.lower() for slot in slots}) != len(slots):
            raise ValueError("a header is named twice")
        return self


class McpConnectArgs(_Slotted):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Annotated[str, Field(pattern=NAME_PATTERN)]
    url: Annotated[str, Field(min_length=1, max_length=2000)]
    headers: Annotated[tuple[HeaderSlot, ...], Field(max_length=MAX_SLOTS)] = ()


class McpInstallArgs(_Slotted):
    model_config = ConfigDict(extra="forbid", frozen=True)

    catalog_name: Annotated[str, Field(min_length=1, max_length=300)]
    package_index: Annotated[int, Field(ge=0)] | None = None
    remote_index: Annotated[int, Field(ge=0)] | None = None
    name: Annotated[str, Field(pattern=NAME_PATTERN)] | None = None
    # Plain (not secret) variables only. A variable the package declares secret is typed by the person.
    env: dict[Annotated[str, Field(max_length=128)], Annotated[str, Field(max_length=2000)]] = Field(
        default_factory=dict, max_length=32)
    headers: Annotated[tuple[HeaderSlot, ...], Field(max_length=MAX_SLOTS)] = ()


def _pick_is_a_secret(ctx: OperationContext, field: InputField, value: str) -> None:
    """The approver's pick names a stored secret they may read (the words never repeat the pick)."""
    if not re.fullmatch(SECRET_NAME_PATTERN, value):
        raise InvalidInput("it is not the name of a stored secret", code="secret_not_found")
    try:
        ctx.services.secrets().get(ctx.tenant_id, value)
    except NotFound:
        raise InvalidInput("it is not the name of a stored secret you may use", code="secret_not_found") from None


def _servers(ctx: OperationContext) -> McpServerService:
    return ctx.services.mcp_servers()


class McpConnect:
    id = "mcp_server.connect"
    tier = 3
    summary = (
        "Connect a remote MCP server by https URL. Name the headers it takes: the person picks a stored secret for each "
        "when they approve, so no credential passes through you. Its tools become available to agents given the server."
    )
    args = McpConnectArgs
    inputs = (_CONFIRM,)
    self_only = False

    def _preview(self, ctx: OperationContext, args: McpConnectArgs) -> tuple[dict[str, Any], bool]:
        """What the service would do with the arguments, and whether the name is free."""
        _checked_slots(args.headers)
        servers = _servers(ctx)
        found = servers.connect_preview(ctx.tenant_id, {
            "name": args.name, "url": args.url,
            "headers": {slot.name: SECRET_REF_PREFIX + "pending" for slot in args.headers},
        })
        return found, not servers.name_taken(ctx.tenant_id, args.name)

    def describe(self, ctx: OperationContext, args: McpConnectArgs) -> Facts:
        found, free = self._preview(ctx, args)
        if not free:
            raise Conflict("an MCP server with this name already exists", code=NAME_TAKEN)
        name = bounded_name(args.name)
        host = found["host"]
        effects = [
            f"the platform calls {host} from now on, on behalf of agents that are given this server",
            "its tools become available to agents given the server; none is given it by this card",
            f"outbound policy: {host} is allowed",
        ]
        if args.headers:
            effects.insert(1, f"sends {_slots_words(args.headers)}, each with a stored secret you pick, never a value you type")
        else:
            effects.insert(1, "sends no credential: no header is configured")
        return Facts(
            title=f"Connect MCP server '{name}'",
            target=studio_target("mcp_server", name, name),
            effects=tuple(effects),
            undo="delete the server",
            needs=("create on MCP servers (an admin); a signed-in person",),
            inputs=_slot_fields(args.headers),
        )

    def subject(self, ctx: OperationContext, args: McpConnectArgs) -> dict[str, Any]:
        try:
            _, free = self._preview(ctx, args)
        except (DefinitionError, ServiceError):  # the URL or a header is refused now: the card is stale
            raise ChangedSinceCard() from None
        return {
            "name_free": free, "url": args.url,
            "slots": [[slot.name.lower(), slot.scheme] for slot in args.headers],
        }

    def authorize(self, ctx: OperationContext, args: McpConnectArgs) -> None:
        ctx.access.require("create", "mcp_server", None)

    def validate_input(self, ctx: OperationContext, field: InputField, value: str) -> None:
        _pick_is_a_secret(ctx, field, value)

    def execute(self, ctx: OperationContext, actor: str, args: McpConnectArgs, inputs: Mapping[str, Any]) -> Outcome:
        created = _servers(ctx).connect_remote(ctx.tenant_id, {
            "name": args.name, "url": args.url, "headers": _header_values(args.headers, inputs),
        })
        return Outcome("succeeded", None, "The server is connected.", {"server_id": created["id"]})


class McpInstall:
    id = "mcp_server.install"
    tier = 3
    summary = (
        "Install an MCP server from the catalog: a package runs as a managed server on the platform, a remote is registered by "
        "URL. Give only plain variables; the person types each secret variable (and picks a secret for each header) when they approve."
    )
    args = McpInstallArgs
    inputs = (_CONFIRM,)
    self_only = False

    def _payload(self, args: McpInstallArgs) -> dict[str, Any]:
        return {
            "catalog_name": args.catalog_name, "package_index": args.package_index, "remote_index": args.remote_index,
            "name": args.name, "env": dict(args.env),
        }

    def _preview(self, ctx: OperationContext, args: McpInstallArgs) -> tuple[dict[str, Any], bool]:
        """What the service would do with the arguments, and whether the server's name is free."""
        _checked_slots(args.headers)
        # A reference is not a value, but which secrets exist is the person's to choose from, not the model's to probe.
        if any(value.startswith(SECRET_REF_PREFIX) for value in args.env.values()):
            raise InvalidInput(
                "env: a variable is given a secret by the person who approves, not by a reference", code=SECRET_VALUE_REFUSED)
        servers = _servers(ctx)
        found = servers.catalog_preview(ctx.tenant_id, self._payload(args))
        if found["kind"] == "package":
            if args.headers:
                raise InvalidInput("headers: a managed server takes variables, not headers", code="invalid_arguments")
            given = [v["name"] for v in found["variables"] if v["secret"] and v["name"] in args.env]
            if given:
                raise InvalidInput(
                    f"env: {', '.join(given)} is a secret the person types when they approve; do not send a value",
                    code=SECRET_VALUE_REFUSED)
        return found, not servers.name_taken(ctx.tenant_id, found["name"])

    def _secret_fields(self, found: dict[str, Any]) -> tuple[InputField, ...]:
        fields: list[InputField] = []
        for variable in found.get("variables", ()):
            if not variable["secret"]:
                continue
            if not _INPUT_VARIABLE.fullmatch(variable["name"]):
                raise InvalidInput(
                    "a secret variable of this package has a name a card cannot ask for", code=UNSUPPORTED_VARIABLE)
            fields.append(InputField(
                name=f"env.{variable['name']}", kind="secret", required=bool(variable["required"]),
                label=f"Value of {variable['name']}"))
        return tuple(fields)

    def describe(self, ctx: OperationContext, args: McpInstallArgs) -> Facts:
        found, free = self._preview(ctx, args)
        if not free:
            raise Conflict("an MCP server with this name already exists", code=NAME_TAKEN)
        name = bounded_name(found["name"])
        title = bounded_name(found["title"] or found["entry"])
        if found["kind"] == "remote":
            fields = _slot_fields(args.headers)
            effects = [
                f"registers the remote server '{title}' (version {found['entry_version']}) at {urlsplit(found['url']).hostname}",
                "the platform calls it from now on, on behalf of agents that are given this server",
                (f"sends {_slots_words(args.headers)}, each with a stored secret you pick" if args.headers
                 else "sends no credential: no header is configured"),
            ]
        else:
            fields = self._secret_fields(found)
            variables = found["variables"]
            effects = [
                f"starts '{title}' (version {found['entry_version']}) on the platform from image {bounded_name(found['image'])}",
                "it runs as a managed server: the platform starts it when an agent calls it and stops it when idle",
                "its tools become available to agents given the server; none is given it by this card",
            ]
            for variable in variables[:MAX_SHOWN_VARIABLES]:
                if variable["secret"]:
                    effects.append(
                        f"{variable['name']}: a secret you type{' (required)' if variable['required'] else ''}; it is sealed with the server")
                elif variable["name"] in found["plain"]:
                    shown = masked_value(variable["name"], found["plain"][variable["name"]])
                    effects.append(f"{variable['name']} = {shown}")
                else:
                    effects.append(f"{variable['name']}: not set{' (required)' if variable['required'] else ''}")
            if len(variables) > MAX_SHOWN_VARIABLES:
                effects.append(f"and {len(variables) - MAX_SHOWN_VARIABLES} more variables")
        if len(fields) + 1 > MAX_INPUT_FIELDS:
            raise InvalidInput(f"a card asks for at most {MAX_INPUT_FIELDS - 1} values besides the name", code=TOO_MANY_INPUTS)
        return Facts(
            title=f"Install MCP server '{name}' from the catalog",
            target=studio_target("mcp_server", name, name),
            effects=tuple(effects),
            undo="delete the server",
            needs=("create on MCP servers (an admin); a signed-in person",),
            inputs=fields,
        )

    def subject(self, ctx: OperationContext, args: McpInstallArgs) -> dict[str, Any]:
        try:
            found, free = self._preview(ctx, args)
        except (DefinitionError, ServiceError):  # withdrawn, changed or refused now: the card is stale
            raise ChangedSinceCard() from None
        return {
            "catalog_name": found["entry"], "entry_version": found["entry_version"], "kind": found["kind"],
            "index": found["index"], "name_free": free, "name": found["name"],
            "variables": [[v["name"], v["required"], v["secret"]] for v in found.get("variables", ())],
            "plain": found.get("plain", {}), "url": found.get("url"), "image": found.get("image"),
            "slots": [[slot.name.lower(), slot.scheme] for slot in args.headers],
        }

    def authorize(self, ctx: OperationContext, args: McpInstallArgs) -> None:
        ctx.access.require("create", "mcp_server", None)

    def validate_input(self, ctx: OperationContext, field: InputField, value: str) -> None:
        if field.kind == "secret":
            # `secret:<name>` is how the service writes a reference; a person types the value itself, and a reference
            # would otherwise be read as one (and its name echoed by a refusal).
            if value.startswith(SECRET_REF_PREFIX):
                raise InvalidInput("it must be the value itself, not a reference to a stored secret")
            return
        _pick_is_a_secret(ctx, field, value)

    def execute(self, ctx: OperationContext, actor: str, args: McpInstallArgs, inputs: Mapping[str, Any]) -> Outcome:
        payload = self._payload(args)
        subject = ctx.subject or {}
        if subject.get("kind") == "remote":
            payload["headers"] = _header_values(args.headers, inputs)
        else:
            typed = {name.removeprefix("env."): value for name, value in inputs.items() if name.startswith("env.")}
            payload["env"] = {**args.env, **typed}
        created = _servers(ctx).install_from_catalog(ctx.tenant_id, payload)
        return Outcome("succeeded", None, "The server is installed.", {"server_id": created["id"]})


__all__ = ["HeaderSlot", "McpConnect", "McpConnectArgs", "McpInstall", "McpInstallArgs"]
