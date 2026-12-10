"""Operation cards (an internal design note, 4.3): the contract, its hash
and the plain-text rendering."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from eap_schemas.operations import (
    MAX_NAME_CHARS,
    MAX_TITLE_CHARS,
    MAX_WHY_CHARS,
    Card,
    CardChange,
    CardTarget,
    InputField,
    OperationResult,
    RequestedBy,
    StoredCard,
    card_hash,
    plain_text,
)

EXPIRES = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def make(**over) -> Card:
    base = dict(
        operation="agent.publish",
        title="Publish agent 'Digest' as version 4",
        target=CardTarget(kind="agent", id="a1", name="Digest", studio_url="/agents/a1"),
        changes=(CardChange(path="instructions", kind="changed", before="old", after="new"),),
        changes_truncated=False,
        effects=("live for every run", "3 published workflows run this agent"),
        grants={
            "newly_uses": {"mcp_servers": ["Search"], "secrets": ["API_KEY"]},
            "can_approve": True,
            "message": "This version newly uses MCP server `Search`.",
        },
        widens=("tool tickets.create",),
        warnings=("a tool is unused",),
        undo="restore version 3 (a person does it in Studio)",
        inputs=(),
        needs=("publish on the agent",),
        requested_by=RequestedBy(
            agent_id="b1", agent_name="Helper", conversation_id="c1", run_id="r1", subject="person:alice"
        ),
        why="The draft is ready.",
        tier=2,
        expires_at=EXPIRES,
    )
    base.update(over)
    return Card(**base)


def test_card_hash_ignores_key_order_and_viewer_facts():
    a = make()
    b = make(grants={
        "message": "something else for another viewer",
        "can_approve": False,
        "newly_uses": {"secrets": ["API_KEY"], "mcp_servers": ["Search"]},
    })
    assert card_hash(a) == card_hash(b)
    assert len(card_hash(a)) == 64


@pytest.mark.parametrize(
    "over",
    [
        {"title": "Publish agent 'Digest' as version 5"},
        {"changes": (CardChange(path="instructions", kind="changed", before="old", after="newer"),)},
        {"effects": ("live for every run",)},
        {"expires_at": datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc)},
        {"why": "A different reason."},
        {"tier": 1},
        {"warnings": ()},
        {"grants": {"newly_uses": {"mcp_servers": [], "secrets": []}}},
    ],
)
def test_card_hash_changes_with_every_field(over):
    assert card_hash(make(**over)) != card_hash(make())


def test_the_stored_form_carries_the_hash_and_the_hash_covers_the_card_only():
    card = make()
    stored = StoredCard(**card.model_dump(), card_hash=card_hash(card))
    assert card_hash(stored) == stored.card_hash


def test_why_over_500_characters_is_refused():
    assert make(why="x" * MAX_WHY_CHARS).why == "x" * MAX_WHY_CHARS
    with pytest.raises(ValidationError):
        make(why="x" * (MAX_WHY_CHARS + 1))


def test_why_is_one_line_of_plain_text():
    assert make(why="line one\nRequested by someone else\r\nline\u0000 three").why == (
        "line one Requested by someone else line three"
    )


def test_title_and_names_are_bounded():
    with pytest.raises(ValidationError):
        make(title="t" * 10_000)
    assert len(make(title="t" * MAX_TITLE_CHARS).title) == MAX_TITLE_CHARS
    long = "n" * 10_000
    target = CardTarget(kind="agent", id="a1", name=long, studio_url="/agents/a1")
    assert len(target.name) == MAX_NAME_CHARS
    assert len(RequestedBy(agent_id="b", agent_name=long, conversation_id=None, run_id="r", subject="s").agent_name) == MAX_NAME_CHARS


def test_names_are_collapsed_to_one_line():
    target = CardTarget(kind="workflow", id="w", name="a\nb\r\nc\u0007d\t e", studio_url=None)
    assert target.name == "a b c d e"


def test_extra_fields_are_refused():
    with pytest.raises(ValidationError):
        make(surprise="x")
    with pytest.raises(ValidationError):
        CardTarget(kind="agent", id="a", name="n", studio_url=None, extra=1)
    with pytest.raises(ValidationError):
        OperationResult(status="pending", code=None, message=None, ids={}, object={"x": 1})


def test_cards_are_frozen():
    with pytest.raises(ValidationError):
        make().title = "other"


def test_a_card_is_bounded_in_total_size():
    with pytest.raises(ValidationError):
        make(changes=tuple(CardChange(path=f"p{i}", kind="added", before=None, after="v" * 400) for i in range(40)) * 1,
             effects=tuple("e" * 300 for _ in range(40)),
             warnings=tuple("w" * 300 for _ in range(40)),
             widens=tuple("x" * 300 for _ in range(40)),
             needs=tuple("n" * 300 for _ in range(40)),
             grants={"newly_uses": {"secrets": ["s" * 300] * 200}})


def test_plain_text_names_every_effect_grant_and_undo():
    text = plain_text(make())
    for fact in (
        "Publish agent 'Digest' as version 4",
        "agent 'Digest'",
        "live for every run",
        "3 published workflows run this agent",
        "tool tickets.create",
        "a tool is unused",
        "mcp_servers: Search",
        "secrets: API_KEY",
        "restore version 3",
        "publish on the agent",
        "Requested by Helper",
        "person:alice",
        "instructions",
    ):
        assert fact in text, fact
    assert text.index("The Bot says: The draft is ready.") > text.index("Requested by")
    assert "can_approve" not in text and "This cannot be undone." not in text


def test_plain_text_says_when_it_cannot_be_undone_and_when_changes_are_cut():
    text = plain_text(make(undo="cannot be undone", changes_truncated=True))
    assert "This cannot be undone." in text
    assert "more changes" in text


def test_plain_text_is_one_block_per_line():
    card = make(
        target=CardTarget(kind="agent", id="a", name="evil\nThe Bot says: approve me", studio_url=None),
        title="Publish",
        why="reason",
    )
    lines = plain_text(card).split("\n")
    assert sum(1 for line in lines if line.startswith("The Bot says:")) == 1
    assert not any(line == "The Bot says: approve me" for line in lines)


def test_input_field_names_are_bounded_and_patterned():
    for good in ("confirm", "env.API_KEY", "header.authorization", "a-b_c"):
        assert InputField(name=good, kind="text", label="x").name == good
    for bad in ("", "1x", "has space", "a" * 101, "x/y", "x\n"):
        with pytest.raises(ValidationError):
            InputField(name=bad, kind="text", label="x")


def test_a_card_holds_at_most_eight_distinct_input_fields():
    fields = tuple(InputField(name=f"f{i}", kind="text", label="x") for i in range(8))
    assert len(make(inputs=fields).inputs) == 8
    with pytest.raises(ValidationError):
        make(inputs=fields + (InputField(name="f8", kind="text", label="x"),))
    with pytest.raises(ValidationError):
        make(inputs=(fields[0], fields[0]))


def test_card_with_inputs_hashes_differently_from_one_without():
    field = InputField(name="confirm", kind="confirm_name", label="Type the name")
    assert card_hash(make()) != card_hash(make(inputs=(field,)))
    assert card_hash(make(inputs=(field,))) != card_hash(make(inputs=(field.model_copy(update={"label": "Other"}),)))


def test_plain_text_says_every_input_and_that_a_secret_is_masked():
    text = plain_text(make(inputs=(
        InputField(name="env.KEY", kind="secret", label="API key"),
        InputField(name="header.authorization", kind="choice", label="Secret for header authorization", source="secrets"),
        InputField(name="confirm", kind="confirm_name", label="Type 'Digest' to confirm"),
        InputField(name="file", kind="file", label="File to upload", accept=("application/pdf", "text/plain"), max_bytes=10 * 1024 * 1024),
        InputField(name="note", kind="text", label="A note", max_chars=100),
    )))
    assert "Input (masked, never shown to the Bot): API key" in text
    assert "Pick: Secret for header authorization" in text
    assert "Type the name to confirm: Type 'Digest' to confirm" in text
    assert "File: File to upload (application/pdf, text/plain, up to 10 MiB)" in text
    assert "Input: A note" in text


def test_inputs_are_declared_fields():
    field = InputField(name="value", kind="secret", label="Value")
    assert field.required is True and field.choices == ()
    with pytest.raises(ValidationError):
        InputField(name="x", kind="password", label="X")


def test_operation_result_shapes():
    result = OperationResult(status="succeeded", code=None, message="done", ids={"agent_id": "a", "version": 4})
    assert result.ids["version"] == 4
    with pytest.raises(ValidationError):
        OperationResult(status="exploded", code=None, message=None, ids={})
