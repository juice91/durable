"""`webhook.enable` and `webhook.update` (tier 3): the two things a Bot may propose about an inbound webhook trigger (design:
"Studio operations as cards", phase 2).

Enabling opens a public URL, so the card says what a signed delivery will start, with which secrets (names only), under
which limits; the person types the trigger's name to confirm and only an interactive person the run acts for may approve it
(rule 3). Updating a trigger that is enabled returns it to `disabled` when the change touches the grant, and the card says so.
Both are carried out by `WebhookTriggerService` as the approver, with its own checks (the card's hash binds the approval to
the configuration the person saw, as `config_hash` does for Studio)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from eap_api.services.errors import Conflict, InvalidInput, NotFound
from eap_api.services.operations.card import bounded_name, masked_value, studio_target
from eap_api.services.operations.executor import ChangedSinceCard
from eap_api.services.operations.registry import Facts, OperationContext, Outcome
from eap_api.services.webhook_triggers import GRANT_FIELDS, canonical
from eap_schemas.operations import CardChange, InputField, one_line

ALREADY_ENABLED = "already_enabled"
ARCHIVED = "webhook_trigger_archived"
NOTHING_TO_CHANGE = "nothing_to_change"
MAX_NAMED_SECRETS = 4
# What `check_enable` says when what the trigger needs has gone since the card was written.
GONE_SINCE_CARD = frozenset({
    "workflow_not_found", "workflow_archived", "version_not_found", "secret_not_found", "secret_ref_invalid",
    "secret_reserved", "secret_invalid",
})
# The columns `update` changes, by the field of the request.
COLUMN = {"version": "workflow_version"}

_CONFIRM = InputField(name="confirm", kind="confirm_name", label="Type the trigger's name to confirm")


class WebhookEnableArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    trigger_id: uuid.UUID


class WebhookChanges(BaseModel):
    """Exactly what `WebhookTriggerService.update` allows (it checks every value); at least one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=500)
    version: int | Literal["latest"] | None = None
    preset_config: dict[str, Any] | None = None
    tolerance_seconds: int | None = None
    actions: dict[str, Any] | None = None
    limits: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "WebhookChanges":
        if not self.given():
            raise ValueError("at least one change is needed")
        return self

    def given(self) -> dict[str, Any]:
        return {key: value for key, value in self.model_dump().items() if value is not None}


class WebhookUpdateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    trigger_id: uuid.UUID
    changes: WebhookChanges


def _as_studio(actor: str) -> str:
    """The actor as a trigger records a person's own change (`user:<id>`, as the routes do), so an approved card reads
    like the same change made in Studio. `actor` is the approving person's id."""
    return f"user:{actor}"


def _shown(value: Any) -> str:
    return value if isinstance(value, str) else canonical(value)


def _version_words(version: int | None) -> str:
    return "the latest published version" if version is None else f"version {version}"


def _secret_names(row: Mapping[str, Any]) -> list[str]:
    return [str(s["ref"]).removeprefix("secret:") for s in row["secrets"]]


class _Trigger:
    """What both entries share: the trigger as the proposer may read it, and what an approval is bound to."""

    inputs = (_CONFIRM,)
    tier = 3
    self_only = False

    def _row(self, ctx: OperationContext, trigger_id: uuid.UUID) -> dict[str, Any]:
        return ctx.services.webhook_triggers().get(ctx.tenant_id, trigger_id)

    def subject(self, ctx: OperationContext, args: Any) -> dict[str, Any]:
        row = self._row(ctx, args.trigger_id)
        return {
            "trigger_id": str(args.trigger_id), "config_hash": row["config_hash"], "status": row["status"],
            "revision": row["revision"], "workflow_version": row["workflow_version"],
            "secrets": [s["ref"] for s in row["secrets"]],
        }

    def authorize(self, ctx: OperationContext, args: Any) -> None:
        row = self._row(ctx, args.trigger_id)
        ctx.access.require("edit", "workflow", row["workflow_id"])


class WebhookEnable(_Trigger):
    id = "webhook.enable"
    summary = "Enable a webhook trigger: its public URL starts accepting signed deliveries that start a run of its workflow."
    args = WebhookEnableArgs

    def describe(self, ctx: OperationContext, args: WebhookEnableArgs) -> Facts:
        triggers = ctx.services.webhook_triggers()
        view = triggers.get(ctx.tenant_id, args.trigger_id)  # the proposer may read it, else not found
        if view["status"] == "archived":
            raise Conflict("the trigger is archived", code=ARCHIVED)
        if view["status"] == "enabled":
            raise Conflict("the trigger is enabled already", code=ALREADY_ENABLED)
        # Everything `enable` checks, but the approver's right to grant the secrets (the approver is not the proposer).
        row = triggers.check_enable(ctx.tenant_id, args.trigger_id, for_request=True)
        name = bounded_name(row["name"])
        workflow = triggers.workflow_name(ctx.tenant_id, row["workflow_id"])
        start = row["actions"].get("start", {})
        limits, secrets = row["limits"], _secret_names(row)
        effects = [
            f"opens a public URL: anyone who can sign a delivery starts a run of workflow '{bounded_name(workflow)}', "
            f"{_version_words(row['workflow_version'])}",
            f"deliveries are checked as '{row['preset']}'"
            + (f" with secret {', '.join(repr(n) for n in secrets[:MAX_NAMED_SECRETS])}" if secrets else ""),
            "payload schema: " + _shown(start.get("payload_schema")),
            "input map: " + _shown(start.get("input_map")),
            f"limits: {limits['rate_per_minute']} deliveries a minute, {limits['max_concurrent_runs']} runs at once, "
            f"{limits['max_runs_per_day']} runs a day, bodies up to {limits['max_body_bytes']} bytes",
            f"a delivery's timestamp may be {row['tolerance_seconds']} seconds off",
        ]
        if len(secrets) > MAX_NAMED_SECRETS:
            effects.append(f"and {len(secrets) - MAX_NAMED_SECRETS} more secrets verify it")
        return Facts(
            title=f"Enable webhook trigger '{name}'",
            target=studio_target("webhook_trigger", str(args.trigger_id), name),
            effects=tuple(effects),
            warnings=tuple(w["message"] for w in triggers.warnings(row)),
            undo="disable it (a card or Studio)",
            needs=("edit on the workflow; an admin when it verifies with a secret; a signed-in person",),
        )

    def authorize(self, ctx: OperationContext, args: WebhookEnableArgs) -> None:
        try:
            ctx.services.webhook_triggers().check_enable(ctx.tenant_id, args.trigger_id)
        except (InvalidInput, NotFound, Conflict) as exc:
            # The workflow, its version or a secret is gone since the card was written: the card is stale, not refused.
            if getattr(exc, "code", None) in GONE_SINCE_CARD:
                raise ChangedSinceCard() from None
            raise

    def execute(self, ctx: OperationContext, actor: str, args: WebhookEnableArgs, inputs: Mapping[str, Any]) -> Outcome:
        seen = (ctx.subject or {}).get("config_hash")
        ctx.services.webhook_triggers().enable(
            ctx.tenant_id, _as_studio(actor), args.trigger_id, config_hash_seen=seen, confirm=True, by_human=True)
        return Outcome("succeeded", None, "The trigger is enabled.", {"trigger_id": str(args.trigger_id)})


class WebhookUpdate(_Trigger):
    id = "webhook.update"
    summary = (
        "Change a webhook trigger's name, description, version, preset config, tolerance, actions or limits. "
        "A change to the grant returns an enabled trigger to disabled."
    )
    args = WebhookUpdateArgs

    def describe(self, ctx: OperationContext, args: WebhookUpdateArgs) -> Facts:
        triggers = ctx.services.webhook_triggers()
        triggers.get(ctx.tenant_id, args.trigger_id)  # the proposer may read it, else not found
        given = args.changes.given()
        # Every refusal of the update itself (a value that is not valid, a name taken, an archived trigger).
        row, changes = triggers.preview_update(ctx.tenant_id, args.trigger_id, given)  # needs `edit` on the workflow
        shown = []
        for field in given:
            column = COLUMN.get(field, field)
            before, after = row[column], changes[column]
            if field == "version":
                before, after = before or "latest", after or "latest"
            if before != after:
                shown.append(CardChange(
                    path=field, kind="changed",
                    before=masked_value(field, _shown(before)), after=masked_value(field, _shown(after))))
        if not shown:
            raise Conflict("the trigger has these values already: there is nothing to change", code=NOTHING_TO_CHANGE)
        grant_changed = changes["config_hash"] != row["config_hash"]
        effects = ["the trigger keeps its public URL and its secrets"]
        if grant_changed and row["status"] != "disabled":
            effects.append(
                f"the trigger is {row['status'].replace('_', ' ')}: this changes what it grants, so it returns to disabled "
                "and stops accepting deliveries until a person enables it again")
        elif grant_changed:
            effects.append("this changes what it grants: a person approves the new configuration when they enable it")
        else:
            effects.append("this does not change what it grants: the trigger stays as it is")
        name = bounded_name(row["name"])
        return Facts(
            title=f"Change webhook trigger '{name}'",
            target=studio_target("webhook_trigger", str(args.trigger_id), name),
            changes=tuple(shown),
            effects=tuple(effects),
            warnings=tuple(w["message"] for w in triggers.warnings({**row, **changes})),
            undo="set the earlier values again",
            needs=("edit on the workflow; a signed-in person",),
        )

    def execute(self, ctx: OperationContext, actor: str, args: WebhookUpdateArgs, inputs: Mapping[str, Any]) -> Outcome:
        revision = (ctx.subject or {}).get("revision")
        ctx.services.webhook_triggers().update(
            ctx.tenant_id, _as_studio(actor), args.trigger_id, args.changes.given(), expected_revision=revision)
        return Outcome("succeeded", None, "The trigger was changed.", {"trigger_id": str(args.trigger_id)})


__all__ = ["GRANT_FIELDS", "WebhookChanges", "WebhookEnable", "WebhookEnableArgs", "WebhookUpdate", "WebhookUpdateArgs"]
