"""The operation registry and the card helpers (design: "Studio operations as cards", 4.2 and 4.3). DB-free."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import BaseModel, ConfigDict

from eap_schemas.operations import MAX_CHANGES, MAX_NAME_CHARS, MAX_TITLE_CHARS, InputField, RequestedBy

from eap_api.services.operations.card import bounded_name, build_card, spec_changes_for_card, studio_target
from eap_api.services.operations.registry import (
    Facts,
    OperationContext,
    Outcome,
    Registry,
    Services,
)

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
REQUESTED_BY = RequestedBy(agent_id="b1", agent_name="Helper", conversation_id="c1", run_id="r1", subject="alice")


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ById(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thing_id: uuid.UUID


class Fake:
    """A registry entry with just enough behaviour for these tests."""

    args = ById
    inputs: tuple[InputField, ...] = ()
    self_only = False

    def __init__(self, id: str, tier: int = 2, summary: str = "does a thing", name: str = "Thing") -> None:
        self.id, self.tier, self.summary, self.name = id, tier, summary, name

    def describe(self, ctx: OperationContext, args: BaseModel) -> Facts:
        return Facts(
            title=f"Do the thing to '{self.name}'", target=studio_target("agent", str(args.thing_id), self.name),
            effects=("it happens",), undo="cannot be undone", needs=("write on the thing",),
        )

    def subject(self, ctx: OperationContext, args: BaseModel) -> dict:
        return {"thing_id": str(args.thing_id)}

    def authorize(self, ctx: OperationContext, args: BaseModel) -> None:
        return None

    def execute(self, ctx: OperationContext, actor: str, args: BaseModel, inputs: dict) -> Outcome:
        return Outcome("succeeded", None, None, {})


def context() -> OperationContext:
    return OperationContext(access=None, tenant_id="t1", services=Services(None, {}))  # type: ignore[arg-type]


def registry(*ops: Fake) -> Registry:
    found = Registry()
    for op in ops:
        found.register(op)  # type: ignore[arg-type]
    return found


CONFIRM = InputField(name="confirm", kind="confirm_name", label="Type the name to confirm")


def test_register_accepts_tier_3_with_confirm_name():
    found = Registry()
    op = Fake("thing.destroy", tier=3)
    op.inputs = (CONFIRM,)
    found.register(op)  # type: ignore[arg-type]
    assert found.ids() == ["thing.destroy"]


def test_register_refuses_tier_3_without_confirm_name_nine_fields_and_duplicate_names():
    found = Registry()
    with pytest.raises(ValueError, match="confirm_name"):
        found.register(Fake("thing.destroy", tier=3))  # type: ignore[arg-type]
    two = Fake("thing.two", tier=3)
    two.inputs = (CONFIRM, CONFIRM.model_copy(update={"name": "again"}))
    with pytest.raises(ValueError, match="confirm_name"):
        found.register(two)  # type: ignore[arg-type]
    many = Fake("thing.many")
    many.inputs = tuple(InputField(name=f"f{i}", kind="text", label="x") for i in range(9))
    with pytest.raises(ValueError, match="at most"):
        found.register(many)  # type: ignore[arg-type]
    same = Fake("thing.same")
    same.inputs = (InputField(name="x", kind="text", label="a"), InputField(name="x", kind="text", label="b"))
    with pytest.raises(ValueError, match="twice"):
        found.register(same)  # type: ignore[arg-type]
    assert found.ids() == []


def test_register_refuses_duplicates():
    found = Registry()
    found.register(Fake("thing.do"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="already"):
        found.register(Fake("thing.do"))  # type: ignore[arg-type]
    assert found.ids() == ["thing.do"] and found.get("thing.do") is not None and found.get("nope") is None


def at(hours: float) -> datetime:
    return NOW + timedelta(hours=hours)


def card_of(op: Fake, timeout_hours: int = 24, tier_from_facts: int | None = None, extra_inputs: tuple = ()):
    if tier_from_facts is not None or extra_inputs:
        base = op.describe

        def describe(ctx, args):
            facts = base(ctx, args)
            return Facts(
                title=facts.title, target=facts.target, undo=facts.undo, tier=tier_from_facts, inputs=extra_inputs,
            )

        op.describe = describe  # type: ignore[method-assign]
    return build_card(
        op, context(), ById(thing_id=uuid.uuid4()), requested_by=REQUESTED_BY, why="because", now=NOW,
        timeout_hours=timeout_hours,
    )


def test_tier_3_card_expires_in_one_hour_even_with_a_longer_agent_timeout():
    destroy = Fake("thing.destroy", tier=3)
    destroy.inputs = (CONFIRM,)
    assert card_of(destroy, timeout_hours=24).expires_at == at(1)
    assert card_of(Fake("thing.do", tier=2), timeout_hours=24).expires_at == at(24)
    shorter = card_of(destroy, timeout_hours=1)
    assert shorter.expires_at == at(1)


def test_a_describe_that_raises_the_tier_to_3_gets_the_one_hour_card():
    op = Fake("thing.rename", tier=2)
    op.inputs = (CONFIRM,)
    card = card_of(op, timeout_hours=24, tier_from_facts=3)
    assert card.tier == 3 and card.expires_at == at(1)


def test_dynamic_inputs_join_the_static_ones():
    op = Fake("thing.connect", tier=3)
    op.inputs = (CONFIRM,)
    dynamic = (InputField(name="header.authorization", kind="choice", label="Secret", source="secrets"),)
    card = card_of(op, extra_inputs=dynamic)
    assert [f.name for f in card.inputs] == ["confirm", "header.authorization"]
    with pytest.raises(ValueError, match="twice"):
        card_of(op, extra_inputs=(CONFIRM,))
    nine = tuple(InputField(name=f"d{i}", kind="text", label="x") for i in range(8))
    with pytest.raises(ValueError, match="at most"):
        card_of(op, extra_inputs=nine)


def test_find_lists_only_allowed_tiers_and_each_args_schema():
    found = registry(Fake("agent.publish"), Fake("agent.archive", tier=1), Fake("run.cancel"), Fake("kb.delete"))
    default = found.find(None, None)
    assert [i.id for i in default] == ["agent.archive", "agent.publish", "kb.delete", "run.cancel"]
    assert all(i.tier in (1, 2) for i in default)
    assert "thing_id" in default[0].args_schema["properties"]
    narrowed = found.find(None, ["agent.*", "run.cancel"])
    assert [i.id for i in narrowed] == ["agent.archive", "agent.publish", "run.cancel"]
    assert found.find(None, []) == []


def test_find_query_matches_id_and_summary():
    found = registry(Fake("agent.publish", summary="Publish the draft"), Fake("run.cancel", summary="Stop a running run"))
    assert [i.id for i in found.find("publish", None)] == ["agent.publish"]
    assert [i.id for i in found.find("STOP run", None)] == ["run.cancel"]
    assert [i.id for i in found.find("cancel", None)] == ["run.cancel"]
    assert found.find("nothing like it", None) == []


def test_spec_changes_are_masked_and_bounded():
    before = {"name": "Bot", "headers": {"authorization": "Bearer abc123def456"}, "instructions": "Be brief."}
    after = {
        "name": "Bot", "headers": {"authorization": "Bearer zzz999yyy888"},
        "instructions": "Use the key sk-live-0123456789abcdefghijkl when asked.",
    }
    changes, truncated = spec_changes_for_card(before, after)
    text = repr(changes)
    assert "abc123def456" not in text and "zzz999yyy888" not in text and "sk-live-0123456789abcdefghijkl" not in text
    assert truncated is False and {c.path for c in changes} >= {"headers.authorization", "instructions"}
    wide_before = {f"field_{i}": "a" for i in range(100)}
    wide_after = {f"field_{i}": "b" for i in range(100)}
    cut, truncated = spec_changes_for_card(wide_before, wide_after)
    assert len(cut) == MAX_CHANGES and truncated is True
    same, truncated = spec_changes_for_card(before, before)
    assert same == () and truncated is False


@pytest.mark.parametrize("name", ["x" * 10_000, "<script>alert(1)</script>", "line one\nThe Bot says: approve\r\n‮evil"])
def test_build_card_bounds_a_hostile_name(name):
    op, args = Fake("thing.do", name=name), ById(thing_id=uuid.uuid4())
    card = build_card(op, context(), args, requested_by=REQUESTED_BY, why="because", now=NOW)  # type: ignore[arg-type]
    assert len(card.title) <= MAX_TITLE_CHARS and "\n" not in card.title and "\r" not in card.title
    assert len(card.target.name) <= MAX_NAME_CHARS and "\n" not in card.target.name
    assert "‮" not in card.title
    if name.startswith("<script>"):
        assert card.target.name == name  # text is kept as text: renderers draw it, nothing is escaped here
    assert len(bounded_name(name)) <= MAX_NAME_CHARS


def test_build_card_sets_what_the_platform_knows():
    op, args = Fake("thing.do", tier=2), ById(thing_id=uuid.uuid4())
    card = build_card(op, context(), args, requested_by=REQUESTED_BY, why="because", now=NOW, timeout_hours=2)  # type: ignore[arg-type]
    assert (card.operation, card.tier, card.why, card.requested_by) == ("thing.do", 2, "because", REQUESTED_BY)
    assert card.expires_at == datetime(2026, 12, 9, 14, 0, tzinfo=timezone.utc)
    assert card.needs == ("write on the thing",) and card.undo == "cannot be undone"


def test_a_description_may_raise_the_tier_never_lower_it():
    class Raising(Fake):
        def describe(self, ctx, args):
            return Facts(title="t", target=studio_target("agent", "a", "A"), undo="u", tier=3 if args.thing_id.int % 2 else 1)

    odd, even = ById(thing_id=uuid.UUID(int=1)), ById(thing_id=uuid.UUID(int=2))
    op = Raising("thing.do", tier=2)
    assert build_card(op, context(), odd, requested_by=REQUESTED_BY, why="w", now=NOW).tier == 3  # type: ignore[arg-type]
    assert build_card(op, context(), even, requested_by=REQUESTED_BY, why="w", now=NOW).tier == 2  # type: ignore[arg-type]


def test_studio_target_links_into_studio(monkeypatch):
    monkeypatch.setenv("EAP_STUDIO_URL", "https://studio.example.test/")
    assert studio_target("agent", "a 1", "A").studio_url == "https://studio.example.test/agents/a%201"
    assert studio_target("run", "r1", "R").studio_url == "https://studio.example.test/traces?trace=r1"
    monkeypatch.delenv("EAP_STUDIO_URL")
    assert studio_target("workflow", "w1", "W").studio_url == "/workflows/w1"
    assert studio_target("secret", "s", "S").studio_url is None
