"""Which run options need more than `run` on the target: the one rule every entry point asks (docs/iam.md, "Run options
that need `edit`").

Running a published version needs `run`. The draft, a model or model settings override, and a `resource_id` other than
the caller's own (that resource's memory is read and written by the run) need `edit` on the agent or workflow. The loopback
dev bearer needs nothing more. A tenant API key names any resource: its server speaks for its end users. A personal key
follows its owner's rule, within its scopes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from eap_iam import EXTRA_DEV_BEARER, Principal, acting_key, key_owner

from eap_api.services.access import Access
from eap_api.services.errors import Forbidden

DRAFT = "draft"
DRAFT_NOT_ALLOWED = "draft_not_allowed"
MODEL_OVERRIDE_NOT_ALLOWED = "model_override_not_allowed"
MODEL_SETTINGS_OVERRIDE_NOT_ALLOWED = "model_settings_override_not_allowed"
RESOURCE_NOT_ALLOWED = "resource_not_allowed"


@dataclass(frozen=True)
class RestrictedOption:
    code: str
    field: str  # the native request field: version, model, model_settings or resource_id
    what: str


_DRAFT = RestrictedOption(DRAFT_NOT_ALLOWED, "version", "run the draft")
_MODEL = RestrictedOption(MODEL_OVERRIDE_NOT_ALLOWED, "model", "override the model")
_SETTINGS = RestrictedOption(MODEL_SETTINGS_OVERRIDE_NOT_ALLOWED, "model_settings", "override the model settings")
_RESOURCE = RestrictedOption(RESOURCE_NOT_ALLOWED, "resource_id", "use another resource id")


def own_resource_ids(principal: Principal) -> frozenset[str] | None:
    """The resource ids the principal may name without `edit`; None: any (a tenant key, and a run it started)."""
    if acting_key(principal) is not None:
        owner = key_owner(principal)
        if owner is None:
            return None
        return frozenset({owner, f"apikey:{acting_key(principal)}"})  # the second is the key's own default resource
    if principal.kind == "run":
        return frozenset({principal.on_behalf_of} if principal.on_behalf_of else ())
    return frozenset({principal.subject})


def restricted_options(
    principal: Principal, *, version: Any = None, model: Any = None, model_settings: Any = None,
    resource_id: str | None = None,
) -> list[RestrictedOption]:
    """The options of a request that need `edit` of this principal, in the order they are reported."""
    found: list[RestrictedOption] = []
    if version == DRAFT:
        found.append(_DRAFT)
    if model is not None:
        found.append(_MODEL)
    if model_settings is not None and model_settings.set_values():
        found.append(_SETTINGS)
    if resource_id is not None:
        own = own_resource_ids(principal)
        if own is not None and resource_id not in own:
            found.append(_RESOURCE)
    return found


def refused_option(
    access: Access | None, kind: str, target_id: str, *, keys_may_author: bool = True, **options: Any
) -> RestrictedOption | None:
    """The first of the request's `options` the caller may not use on the target, or None. `keys_may_author` False
    (AG-UI): an API key never runs the draft or overrides the model, whatever its rights. `access` None is an internal
    caller. The policy engine is asked only when an option needs it."""
    if access is None or access.principal.extra.get(EXTRA_DEV_BEARER) is True:
        return None
    found = restricted_options(access.principal, **options)
    if found and not keys_may_author and access.principal.kind == "api_key":
        never = next((o for o in found if o is not _RESOURCE), None)
        if never is not None:
            return never
    if not found or access.allowed("edit", kind, str(target_id)):
        return None
    return found[0]


def require_run_options(access: Access | None, kind: str, target_id: str, **options: Any) -> None:
    """403 for the first refused option (see `refused_option`), as the compact list the run routes answer for a bad
    option: `{"detail": [{"loc": ["body", <field>], "msg", "type": <code>}]}`."""
    refused = refused_option(access, kind, target_id, **options)
    if refused is None:
        return
    message = f"you need the right to edit the target to {refused.what}"
    raise Forbidden(
        message, code=refused.code,
        detail_object=[{"loc": ["body", refused.field], "msg": message, "type": refused.code}],
    )


__all__ = [
    "DRAFT_NOT_ALLOWED",
    "MODEL_OVERRIDE_NOT_ALLOWED",
    "MODEL_SETTINGS_OVERRIDE_NOT_ALLOWED",
    "RESOURCE_NOT_ALLOWED",
    "RestrictedOption",
    "own_resource_ids",
    "refused_option",
    "require_run_options",
    "restricted_options",
]
