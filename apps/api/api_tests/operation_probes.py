"""Private operation entries for the input-card tests: one takes a field of each kind, one is tier 3, two echo a value.

They are registered for one test (`probes` fixture) next to the fixtures of `test_operation_approval.py`. `STATE` records
what `execute` was given, as plain Python values, so a test can say what reached it and, with the marker scan, what did not.
"""

from __future__ import annotations

import uuid

import pytest
from pydantic import BaseModel, ConfigDict

from eap_schemas.operations import InputField

from eap_api.services.errors import Conflict, ServiceError
from eap_api.services.operations.card import studio_target
from eap_api.services.operations.registry import OPERATIONS, Facts, Outcome

# One recognisable fake value: it must appear in no table, log, answer or stream (the leak tests scan for it).
FAKE_VALUE = "fake-input-marker-7f3a91"

STATE: dict = {}


class ThingArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thing_id: str


class _Probe:
    args = ThingArgs
    self_only = False
    summary = "A probe"

    def describe(self, ctx, args):
        return Facts(
            title=f"Change '{args.thing_id}'", target=studio_target("workflow", args.thing_id, args.thing_id),
            effects=("it is changed",), undo="change it back",
        )

    def subject(self, ctx, args):
        return {"thing_id": args.thing_id}

    def authorize(self, ctx, args):
        return None

    def execute(self, ctx, actor, args, inputs):
        STATE["got"].append(dict(inputs))
        STATE["executed"].append((actor, ctx.access.principal.subject, args.thing_id))
        return Outcome("succeeded", None, "The thing was changed.", {"thing": args.thing_id})


class Keyed(_Probe):
    """Tier 1 with one field of each kind."""

    id = "test.keyed"
    tier = 1
    inputs = (
        InputField(name="key", kind="secret", label="API key"),
        InputField(name="note", kind="text", label="A note", max_chars=20, required=False),
        InputField(name="color", kind="choice", label="A colour", choices=("red", "green"), required=False),
        InputField(name="pick", kind="choice", label="A stored secret", source="secrets", required=False),
        InputField(name="file", kind="file", label="A file", accept=("text/plain",), max_bytes=1024, required=False),
    )

    def validate_input(self, ctx, field, value):
        if field.kind == "secret":  # the hook is also asked about a secret: this probe takes any
            return
        known = STATE["secrets"] if field.kind == "choice" else STATE["files"]
        if value not in known:
            raise ServiceError("it is not there", code="not_found")


class Destroy(_Probe):
    """Tier 3: the typed name is the only field."""

    id = "test.destroy"
    tier = 3
    inputs = (InputField(name="confirm", kind="confirm_name", label="Type the name to confirm"),)


class Echo(_Probe):
    """Takes a secret and, on `thing_id` fail-*, repeats it in a refusal; on echo-*, in its success message."""

    id = "test.echo"
    tier = 2
    inputs = (InputField(name="key", kind="secret", label="API key"),)

    def execute(self, ctx, actor, args, inputs):
        STATE["got"].append(dict(inputs))
        if args.thing_id.startswith("fail-"):
            raise Conflict(f"the service refused {inputs['key']}", code="refused_value")
        if args.thing_id.startswith("echo-"):
            return Outcome("succeeded", None, f"stored {inputs['key']} ok", {"thing": args.thing_id})
        if args.thing_id.startswith("boom-"):
            raise RuntimeError(f"unexpected {inputs['key']}")
        return Outcome("succeeded", None, "stored", {"thing": args.thing_id})


PROBES = (Keyed(), Destroy(), Echo())


@pytest.fixture
def probes(monkeypatch):
    STATE.clear()
    STATE.update(got=[], executed=[], secrets={"prod-key"}, files={str(uuid.uuid4())})
    for entry in PROBES:
        monkeypatch.setitem(OPERATIONS._ops, entry.id, entry)
    return STATE


def allow(bot, *operations: str) -> None:
    """The Bot's published spec names these operations in `operations.allow` (a tier 3 operation is offered only so)."""
    import json

    bot.world.sql(
        "UPDATE agent_versions SET spec = jsonb_set(spec, '{operations}', CAST(:ops AS jsonb)) WHERE agent_id = :a",
        ops=json.dumps({"allow": list(operations)}), a=bot.agent_id,
    )
