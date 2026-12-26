"""`secret.set_tags` (tier 1) and `secret.delete` (tier 3): the two things a Bot may propose about a stored secret (design:
"Studio operations as cards", phase 2). Neither reads or says a value: the cards name the secret, its tags and where it is
used, and nothing else. Storing a value stays with the person (`secrets.request`).

`secret.delete` is the destructive one: its card says what stops working, the person types the secret's name to confirm,
and only an interactive person the run acts for may approve it (rule 3)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from eap_api.services.errors import Conflict
from eap_api.services.operations.card import bounded_name, studio_target
from eap_api.services.operations.registry import Facts, OperationContext, Outcome
from eap_api.services.secrets import SECRET_IN_USE, SECRET_NOT_FOUND, checked_tags
from eap_schemas.operations import CardChange, InputField
from eap_schemas.secrets import SECRET_NAME_PATTERN

NOTHING_TO_CHANGE = "nothing_to_change"
MAX_NAMED_USES = 8
# A use of these kinds stops the platform deleting the secret (`secret_in_use`).
BLOCKING_KINDS = frozenset({"mcp_server", "connection", "webhook_trigger", "oauth_client"})

_KIND_WORDS = {
    "agent": "agent", "workflow": "workflow", "mcp_server": "MCP server", "connection": "connection",
    "webhook_trigger": "webhook trigger", "oauth_client": "OAuth client",
}


class SecretSetTagsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Annotated[str, Field(pattern=SECRET_NAME_PATTERN)]
    # Each tag is checked by `checked_tags` when the card is written (a position, never the text, is said).
    tags: Annotated[list[str], Field(max_length=20)]


class SecretDeleteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: Annotated[str, Field(pattern=SECRET_NAME_PATTERN)]


class SecretSetTags:
    id = "secret.set_tags"
    tier = 1
    summary = "Replace the tags of a stored secret. The value is not read and no server restarts."
    args = SecretSetTagsArgs
    inputs: tuple = ()
    self_only = False

    def describe(self, ctx: OperationContext, args: SecretSetTagsArgs) -> Facts:
        current = ctx.services.secrets().get(ctx.tenant_id, args.name)  # the proposer may read it, else not found
        tags = checked_tags(args.tags)
        if tags == current["tags"]:
            raise Conflict("the secret has these tags already: there is nothing to change", code=NOTHING_TO_CHANGE)
        name = bounded_name(args.name)
        return Facts(
            title=f"Change the tags of secret '{name}'",
            target=studio_target("secret", args.name, name),
            changes=(CardChange(path="tags", kind="changed", before=current["tags"], after=tags),),
            effects=("tags label the secret; its value is not read and no server restarts",),
            undo="set the old tags again",
            needs=("edit on the secret",),
        )

    def subject(self, ctx: OperationContext, args: SecretSetTagsArgs) -> dict[str, Any]:
        current = ctx.services.secrets().get(ctx.tenant_id, args.name)
        return {"name": args.name, "tags": current["tags"]}

    def authorize(self, ctx: OperationContext, args: SecretSetTagsArgs) -> None:
        ctx.access.require("edit", "secret", args.name)

    def execute(self, ctx: OperationContext, actor: str, args: SecretSetTagsArgs, inputs: Mapping[str, Any]) -> Outcome:
        ctx.services.secrets().set_tags(ctx.tenant_id, args.name, {"tags": checked_tags(args.tags)})
        return Outcome("succeeded", None, "The tags were changed.", {"name": args.name})


class SecretDelete:
    id = "secret.delete"
    tier = 3
    summary = "Delete a stored secret. Whatever refers to secret:<name> fails when it uses it; a person stores it again."
    args = SecretDeleteArgs
    inputs = (InputField(name="confirm", kind="confirm_name", label="Type the secret's name to delete it"),)
    self_only = False

    def describe(self, ctx: OperationContext, args: SecretDeleteArgs) -> Facts:
        ctx.services.secrets().get(ctx.tenant_id, args.name)  # the proposer may read it, else not found
        usages = ctx.services.secret_usages()
        # The right to read the secret is proven above, so the card says it exists; the uses are filtered as the proposer
        # may read them, and the rest is counted.
        found = usages.facts(ctx.tenant_id, args.name, check_read=False)
        every = usages.all_uses(ctx.tenant_id, args.name)
        seen = found["used_by"]
        name = bounded_name(args.name)
        effects = [
            f"{_KIND_WORDS.get(use['kind'], use['kind'])} '{bounded_name(use['name'])}' uses it" for use in seen[:MAX_NAMED_USES]
        ]
        if len(seen) > MAX_NAMED_USES:
            effects.append(f"and {len(seen) - MAX_NAMED_USES} more uses you can see")
        hidden = len(every) - len(seen)
        if hidden > 0:
            effects.append(f"{hidden} more {'use' if hidden == 1 else 'uses'} you cannot see")
        effects.append(f"agents and workflows that refer to secret:{args.name} fail when they use it")
        warnings: list[str] = []
        if found["incomplete"]:
            warnings.append("not every use could be found, so there may be more than the card lists")
        if any(kind in BLOCKING_KINDS and not archived for kind, _id, archived in every):
            warnings.append(
                "a managed MCP server, a connection, a webhook trigger or an OAuth client uses it: the platform refuses to "
                f"delete it until they do not ({SECRET_IN_USE})")
        return Facts(
            title=f"Delete secret '{name}'",
            target=studio_target("secret", args.name, name),
            effects=tuple(effects),
            warnings=tuple(warnings),
            undo="cannot be undone: the value is gone; a person stores it again",
            needs=("archive on the secret",),
        )

    def subject(self, ctx: OperationContext, args: SecretDeleteArgs) -> dict[str, Any]:
        ctx.services.secrets().get(ctx.tenant_id, args.name)  # gone: the card is stale
        uses = ctx.services.secret_usages().all_uses(ctx.tenant_id, args.name)
        return {"name": args.name, "exists": True, "used_by": [f"{kind}:{use_id}" for kind, use_id, _archived in uses]}

    def authorize(self, ctx: OperationContext, args: SecretDeleteArgs) -> None:
        ctx.access.require("archive", "secret", args.name)

    def execute(self, ctx: OperationContext, actor: str, args: SecretDeleteArgs, inputs: Mapping[str, Any]) -> Outcome:
        ctx.services.secrets().delete(ctx.tenant_id, args.name)  # a secret in use is a ServiceError with its code
        return Outcome("succeeded", None, "The secret was deleted.", {"name": args.name})


__all__ = ["SECRET_NOT_FOUND", "SecretDelete", "SecretDeleteArgs", "SecretSetTags", "SecretSetTagsArgs"]
