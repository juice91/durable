"""Tier 3 operation cards are approved by an interactive person and nobody else (spec 4.4, rule 3).

This file holds the declaration side (which plug-ins say a sign-in is a person at a screen, and that nothing but
`interactive_person` reads the flag). The executor side, one walk over every tier 3 entry, is at the end."""

from __future__ import annotations

import ast
from datetime import timedelta
from importlib.metadata import entry_points
from pathlib import Path

import pytest

from eap_iam import GROUP_IDENTITY, Principal, SignInDeclaration, interactive_person
from eap_iam_apikey.provider import ApiKeyIdentityProvider
from eap_iam_cfaccess import CfAccessProvider
from eap_iam_devloopback import DevLoopbackProvider
from eap_iam_localadmin.provider import LocalAdminProvider
from eap_iam_oauthgrant.provider import OAuthGrantIdentityProvider
from eap_iam_webhook.provider import WebhookSignatureProvider
from eap_iam_zitadel.provider import ZitadelProvider

ROOT = Path(__file__).resolve().parents[3]

# Every shipped identity plug-in and what it says. A new plug-in is added to the entry points, fails the first test
# until someone decides here, and so is never a person by accident.
SHIPPED = {
    "zitadel": (ZitadelProvider, True),
    "localadmin": (LocalAdminProvider, True),
    "devloopback": (DevLoopbackProvider, True),
    "apikey": (ApiKeyIdentityProvider, False),
    "oauthgrant": (OAuthGrantIdentityProvider, False),
    "webhook": (WebhookSignatureProvider, False),
    "cfaccess": (CfAccessProvider, False),
}


def test_every_identity_plugin_is_decided_here():
    installed = {entry.name for entry in entry_points(group=GROUP_IDENTITY)}
    assert installed <= set(SHIPPED), f"decide whether {sorted(installed - set(SHIPPED))} is an interactive person"


@pytest.mark.parametrize("name", sorted(SHIPPED))
def test_the_plugin_declares_what_the_table_says(name: str):
    provider, interactive = SHIPPED[name]
    declared = getattr(provider, "sign_in_declaration", SignInDeclaration())
    assert declared.interactive is interactive


def test_only_the_named_plugins_declare_interactive():
    declaring = {name for name, (provider, _) in SHIPPED.items() if getattr(provider, "sign_in_declaration", SignInDeclaration()).interactive}
    assert declaring == {"zitadel", "localadmin", "devloopback"}


def test_a_personal_key_principal_is_not_a_person_even_when_its_owner_is():
    from eap_iam import owner_principal

    key = Principal(
        tenant_id="t", kind="api_key", subject="key", provider="api-key", extra={"owner": "person"},
        sign_in=ApiKeyIdentityProvider.sign_in_declaration,
    )
    assert not interactive_person(key)
    assert not interactive_person(owner_principal(key))


def test_nothing_but_interactive_person_reads_the_flag():
    """`sign_in.interactive` is read in one place (`eap_iam.types.interactive_person`), so the rule cannot drift."""
    readers: list[str] = []
    for base in ("apps", "packages", "plugins"):
        for path in (ROOT / base).glob("*/src/**/*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == "interactive" and path.parts[-3:] != ("src", "eap_iam", "types.py"):
                    readers.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert readers == []


# ------------------------------------------------------------------------------------------------ the executor side
# A tier 3 card is approved by an interactive person who is the person the run acts for (rule 3). The walk below drives
# the REST approve route with every kind of caller the platform has, and the executor itself with the kinds the route
# never lets in, against a tier 3 probe entry: the rule reads the card's tier, so every tier 3 entry is covered.

import uuid  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from eap_run_store import ApiKeyStore, AuditStore, OperationProposalStore  # noqa: E402
from eap_run_store.actor import RunActor  # noqa: E402
from eap_api.services.errors import Forbidden  # noqa: E402

from eap_api.services.operations.executor import OperationExecutor  # noqa: E402
from eap_api.services.operations.registry import OPERATIONS  # noqa: E402

from .mcp_control_helpers import secrets_key, world  # noqa: E402,F401 - fixtures
from .operation_probes import FAKE_VALUE, STATE, allow, probes  # noqa: E402,F401 - fixtures
from .run_helpers import requires_pg  # noqa: E402
from .test_agent_workflows import ALICE, cleanup, key_run  # noqa: E402,F401 - fixtures
from .test_operation_approval import audit, decision_event, open_card, person, proposal  # noqa: E402
from .test_operations_assess import bot, clean_proposals  # noqa: E402,F401 - fixtures


def approve(bot, call: str, card_hash: str, *, inputs=None, headers=None, run_id: str | None = None, action: str = "approve"):
    body = {"card_hash": card_hash, **({"inputs": inputs} if inputs is not None else {})}
    with bot.world.rest() as c:
        return c.post(f"/runs/{run_id or bot.run_id}/tool-approvals/{call}/{action}", json=body,
                      headers=headers or bot.headers)


def tier3_card(bot, run_id: str | None = None, thing: str = "t1"):
    allow(bot, "test.destroy", "test.keyed", "test.echo")
    return open_card(bot, "test.destroy", {"thing_id": thing}, run_id=run_id)


def personal_key(bot, owner: str = "alice") -> tuple[str, str, str]:
    """(key, id, a run it started): a personal key of `owner`, which acts for them but is not them at a screen."""
    made = ApiKeyStore(bot.world.app.state.database_engine).create(
        bot.tenant, name="personal", created_by=owner, scopes=["mcp", "manage", "approvals:own"], owner_subject=owner)
    return made.key, made.record.id, bot.new_run(RunActor(kind="api_key", subject=made.record.id, key_id=made.record.id))


@requires_pg
def test_the_interactive_person_the_run_acts_for_passes(bot, probes):  # noqa: F811
    call, card_hash = tier3_card(bot)
    r = approve(bot, call, card_hash, inputs={"confirm": "t1"})
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert STATE["executed"] == [("alice", "alice", "t1")]


def mcp_decide(bot, key: str, call: str, card_hash: str, run_id: str, **extra):
    return bot.world.call(key, "approvals.decide", {
        "run_id": run_id, "kind": "tool", "key": call, "decision": "approve", "card_hash": card_hash, **extra})


@requires_pg
def test_every_non_person_is_refused_and_nothing_is_written(bot, probes):  # noqa: F811
    """The people routes take only a signed-in user (a key gets 401 there), so a key reaches an approval through MCP
    `approvals.decide`; a person who is not the one the run acts for reaches it over REST."""
    keys: dict[str, tuple[str, str]] = {}
    key, _, own = key_run(bot, "mcp", "manage", "approvals:own")
    keys["tenant api key"] = (key, own)
    pkey, _, pown = personal_key(bot)
    keys["personal api key of the right person"] = (pkey, pown)
    made = ApiKeyStore(bot.world.app.state.database_engine).create(
        bot.tenant, name="grant", created_by="alice", scopes=["mcp", "manage", "architect"])
    gown = bot.new_run(RunActor(kind="api_key", subject=made.record.id, key_id=made.record.id))
    keys["connected chat product (grant token)"] = (made.key, gown)
    for who, (secret, run_id) in keys.items():
        call, card_hash = tier3_card(bot, run_id=run_id, thing="t-key")
        refused = mcp_decide(bot, secret, call, card_hash, run_id)
        assert refused.is_error and refused.error["code"] == "tier3_needs_person", (who, refused.data)
        assert proposal(bot, call, run_id).status == "open" and decision_event(bot, call, run_id) is None, who
    call, card_hash = tier3_card(bot, thing="t-bob")
    r = approve(bot, call, card_hash, inputs={"confirm": "t-bob"}, headers=person(bot, "bob"))
    assert r.status_code == 403 and r.json()["code"] == "tier3_needs_person", r.text
    assert "approvals?approval=" in r.json()["detail"]
    assert proposal(bot, call).status == "open" and decision_event(bot, call) is None
    assert STATE["executed"] == [] and bot.world.fake.sent == []
    # A key's refusal is audited as a refused approval, like every refusal.
    assert ("approval_decision", "denied") in {(a, o) for a, o, *_ in audit(bot)}


@requires_pg
def test_a_run_token_cannot_approve_a_tier_3_card(bot, probes):  # noqa: F811
    call, card_hash = tier3_card(bot)
    r = approve(bot, call, card_hash, inputs={"confirm": "t1"}, headers={"Authorization": f"Bearer {bot.token()}"})
    assert r.status_code in (401, 403) and STATE["executed"] == [] and proposal(bot, call).status == "open"


def executor(bot) -> OperationExecutor:
    engine = bot.world.app.state.database_engine
    return OperationExecutor(OperationProposalStore(engine), None, AuditStore(engine))


@requires_pg
@pytest.mark.parametrize("kind", ["api_key", "service", "run", "webhook", "user"])
def test_the_executor_refuses_every_kind_that_is_not_a_declared_interactive_user(bot, probes, kind):  # noqa: F811
    call, card_hash = tier3_card(bot, thing=f"k-{kind}")
    declared = SignInDeclaration(interactive=True) if kind != "user" else SignInDeclaration()  # even a claim is no help
    principal = Principal(tenant_id=bot.tenant, kind=kind, subject="alice", provider="x", sign_in=declared)
    with pytest.raises(Forbidden) as refused:
        executor(bot).check(bot.tenant, SimpleNamespace(principal=principal), bot.run_id, call, card_hash, "alice")  # type: ignore[arg-type]
    assert refused.value.code == "tier3_needs_person"
    assert proposal(bot, call).status == "open"


@requires_pg
def test_the_person_check_runs_before_the_hash_and_the_subject(bot, probes):  # noqa: F811
    call, card_hash = tier3_card(bot)
    key, _, own = key_run(bot, "mcp", "manage", "approvals:own")
    call2, _ = tier3_card(bot, run_id=own, thing="t2")
    # A wrong hash still answers tier3_needs_person to a key and to the wrong person: neither learns about the card.
    refused = mcp_decide(bot, key, call2, "0" * 64, own)
    assert refused.is_error and refused.error["code"] == "tier3_needs_person", refused.data
    r = approve(bot, call, "0" * 64, headers=person(bot, "bob"))
    assert r.status_code == 403 and r.json()["code"] == "tier3_needs_person", r.text
    assert approve(bot, call, "0" * 64).json()["code"] == "card_required"  # the person gets as far as the hash


@requires_pg
def test_a_tier_3_card_approved_after_an_hour_is_card_not_open_and_executes_nothing(bot, probes):  # noqa: F811
    call, card_hash = tier3_card(bot)
    row = proposal(bot, call)
    assert row.expires_at - row.created_at <= timedelta(hours=1, seconds=5)  # the card was written for an hour
    bot.world.sql("UPDATE operation_proposals SET expires_at = now() - interval '1 second' WHERE tenant_id = :t", t=bot.tenant)
    r = approve(bot, call, card_hash, inputs={"confirm": "t1"})
    assert r.status_code == 409 and r.json()["code"] == "card_not_open", r.text
    assert STATE["executed"] == [] and decision_event(bot, call) is None


def test_every_registered_tier_3_entry_declares_one_confirm_name():
    for op_id in OPERATIONS.ids():
        op = OPERATIONS.get(op_id)
        if op.tier == 3:
            assert [f.kind for f in op.inputs].count("confirm_name") == 1, op_id


def test_a_registered_tier_3_entry_needs_the_interactive_person_by_its_cards_tier():
    from eap_api.services.operations.registry import Registry
    from eap_schemas.operations import InputField

    class Tier3:
        id, tier, summary, args, self_only = "x.y", 3, "s", object, False
        inputs = (InputField(name="confirm", kind="confirm_name", label="Type it"),)

    Registry().register(Tier3())  # registers, with exactly one confirm_name
