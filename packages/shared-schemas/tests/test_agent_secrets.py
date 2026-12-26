"""`AgentSpec.secrets` (docs/secrets.md, "Secrets an agent declares"): the field, the extractor and the warnings."""

import pytest

from eap_schemas import AgentSpec, ModelRef, canonical_spec_hash
from eap_schemas.permissions import grant_uses, implied_permissions, secret_warnings

MODEL = ModelRef(provider="test", name="echo")


def test_an_agent_without_declared_secrets_keeps_its_json_and_hash():
    bare = AgentSpec(name="a", model=MODEL)
    assert "secrets" not in bare.model_dump(mode="json")
    assert canonical_spec_hash(AgentSpec(name="a", model=MODEL, secrets=())) == canonical_spec_hash(bare)
    declared = AgentSpec(name="a", model=MODEL, secrets=("crm_token", "feed.key-2"))
    assert declared.model_dump(mode="json")["secrets"] == ["crm_token", "feed.key-2"]
    assert AgentSpec.model_validate(declared.model_dump(mode="json")) == declared
    assert canonical_spec_hash(declared) != canonical_spec_hash(bare)


@pytest.mark.parametrize("bad", [["secret:crm_token"], ["CRM"], [""], ["a b"], ["x\n"], ["a", "a"],
                                 [f"s{i}" for i in range(33)]])
def test_declared_secrets_are_valid_unique_and_bounded(bad):
    with pytest.raises(ValueError):
        AgentSpec(name="a", model=MODEL, secrets=bad)


def test_the_extractor_counts_declared_secrets_and_still_not_prose():
    spec = {"secrets": ["declared"], "instructions": "use secret:in_prose", "description": "secret:other"}
    assert implied_permissions(spec, "agent").permissions.secrets == ("declared",)
    assert grant_uses(spec, "agent").secrets == ("declared",)
    assert implied_permissions(spec, "workflow").permissions.secrets == ()  # an agent's field only


def _codes(spec, **over):
    facts = {"existing": {"declared", "held", "kept", "in_prose"}, "reserved": {"kept"}, "granted": set(), **over}
    return [(w["code"], w["path"]) for w in secret_warnings(spec, **facts)]


def test_warnings_for_unknown_reserved_and_prose_only_names():
    assert _codes({"secrets": ["ghost", "kept", "declared"]}) == [
        ("secret_not_found", "secrets.ghost"), ("secret_reserved", "secrets.kept")]
    assert _codes({"instructions": "Send secret:in_prose."}) == [("secret_only_in_instructions", "instructions.in_prose")]
    assert _codes({"instructions": "Send secret:kept"}) == [("secret_reserved", "instructions.kept")]
    (warning,) = secret_warnings({"instructions": "x secret:ghost"}, existing=set(), reserved=set(), granted=set())
    assert warning["message"].startswith("The instructions name secret `ghost`, but this agent has no access to it")


@pytest.mark.parametrize("spec, over", [
    ({"instructions": "secret:in_prose", "secrets": ["in_prose"]}, {}),  # declared
    ({"instructions": "secret:held"}, {"granted": {"held"}}),  # already granted
    ({"instructions": "secret:in_prose", "tools": ["x"], "model": {"a": "secret:in_prose"}}, {}),  # a literal reference
    ({"instructions": "secret:in_prose"}, {"covered": ("in_prose",)}),  # a workflow tool's
    ({"instructions": "secret:in_prose"}, {"granted": None}),  # nothing keeps grants: nothing is refused
    ({"instructions": "the form is secret:<name>"}, {}),
])
def test_no_prose_warning_when_the_name_is_covered_or_nothing_is_enforced(spec, over):
    assert _codes(spec, **over) == []
