"""`secret.set_tags` (tier 1) and `secret.delete` (tier 3) as operation cards: who may approve them, what the card says
(never a value), what changes between the card and the approval, and what is written when it is approved."""

from __future__ import annotations

import json
import uuid

import pytest
from eap_db.testing import delete_tenant_rows

from eap_api.services.errors import Forbidden
from eap_api.services.operations.registry import OPERATIONS

from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .operation_probes import allow
from .run_helpers import requires_pg
from .test_agent_workflows import ALICE, cleanup  # noqa: F401 - fixtures
from .test_operation_approval import audit, decide, decision_event, open_card, person, proposal
from .test_operations_assess import bot, clean_proposals, ok, post  # noqa: F401 - fixtures

pytestmark = requires_pg

# A recognisable fake value: it must be in no card, answer, row or log (the scan at the end of each test).
FAKE_VALUE = "fake-secret-marker-5c21d8"


@pytest.fixture(autouse=True)
def _clean(world):  # noqa: F811
    yield
    with world.app.state.database_engine.begin() as conn:
        for tenant in world.tenants:
            delete_tenant_rows(conn, tenant, "workflow_versions", "workflows", "tenant_secrets", "audit_log")


def put(bot, name: str, tags: list[str] | None = None, tenant_headers: dict | None = None) -> None:
    body = {"value": FAKE_VALUE, **({"tags": tags} if tags is not None else {})}
    with bot.world.rest() as c:
        r = c.put(f"/secrets/{name}", json=body, headers=tenant_headers or bot.headers)
    assert r.status_code == 200, r.text


def secrets_of(bot, headers: dict | None = None) -> dict[str, list[str]]:
    with bot.world.rest() as c:
        r = c.get("/secrets", headers=headers or bot.headers)
    assert r.status_code == 200, r.text
    return {s["name"]: s["tags"] for s in r.json()}


def use_it(bot, name: str) -> str:
    """A workflow draft that refers to the secret (the usage index finds it)."""
    step = {"id": "post", "type": "tool", "tool_id": "http.request",
            "input": {"method": "POST", "url": "https://example.com/x", "headers": {"Authorization": f"secret:{name}"}}}
    spec = {"name": f"W{uuid.uuid4().hex[:6]}", "input_schema": {"type": "object"}, "start": "post", "steps": [step]}
    with bot.world.rest() as c:
        r = c.post("/workflows", json={"spec": spec}, headers=bot.headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def propose_tags(bot, name: str, tags: list[str], **kw):
    return open_card(bot, "secret.set_tags", {"name": name, "tags": tags}, **kw)


def propose_delete(bot, name: str, **kw):
    allow(bot, "secret.delete")
    return open_card(bot, "secret.delete", {"name": name}, **kw)


def audit_rows(bot, action: str):
    return bot.world.sql(
        "SELECT actor_subject, resource_id, detail FROM audit_log WHERE tenant_id = :t AND action = :a ORDER BY at, id",
        t=bot.tenant, a=action)


def scan_for_the_value(bot) -> None:
    """The fake value is in no row the operations wrote."""
    for table in ("operation_proposals", "audit_log", "execution_events"):
        rows = bot.world.sql(f"SELECT CAST(t AS text) FROM {table} t WHERE tenant_id = :t", t=bot.tenant)
        assert not [r for r in rows if FAKE_VALUE in r[0]], table


# ------------------------------------------------------------------------------------------------------ set_tags


def test_set_tags_runs_as_the_approver_and_audits_the_tag_change(bot):
    put(bot, "crm", ["env:dev"])
    call, card_hash = propose_tags(bot, "crm", ["env:prod", "team:sales"])
    row = proposal(bot, call)
    assert (row.operation, row.tier) == ("secret.set_tags", 1) and "crm" in row.summary
    r = decide(bot, call, card_hash=card_hash, headers=person(bot, "bob"))
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert secrets_of(bot) == {"crm": ["env:prod", "team:sales"]}
    actor, resource, detail = audit_rows(bot, "secret.tags_change")[-1]  # the first is the PUT that stored the tags
    assert (actor, resource) == ("bob", "crm") and "env:prod" in detail["added"] and detail["removed"] == "env:dev"
    ((who, *_),) = audit_rows(bot, "operation.secret.set_tags")
    assert who == "bob"
    scan_for_the_value(bot)


def test_tags_changed_after_the_card_is_changed_since_card(bot):
    put(bot, "crm", ["env:dev"])
    call, card_hash = propose_tags(bot, "crm", ["env:prod"])
    with bot.world.rest() as c:
        assert c.put("/secrets/crm/tags", json={"tags": ["env:test"]}, headers=bot.headers).status_code == 200
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert secrets_of(bot) == {"crm": ["env:test"]}


def test_secret_deleted_after_the_card_is_stale_not_a_500(bot):
    put(bot, "crm", ["env:dev"])
    call, card_hash = propose_tags(bot, "crm", ["env:prod"])
    with bot.world.rest() as c:
        assert c.delete("/secrets/crm", headers=bot.headers).status_code in (200, 204)
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    # The card is closed with a denial the Bot reads; nothing was changed and nothing was written.
    assert proposal(bot, call).status == "stale" and secrets_of(bot) == {}
    assert audit_rows(bot, "operation.secret.set_tags") == []


def test_approver_without_edit_gets_403_and_nothing_is_written(bot, monkeypatch):
    from eap_api.services.access import Access

    put(bot, "crm", ["env:dev"])
    call, card_hash = propose_tags(bot, "crm", ["env:prod"])
    real = Access.require

    def require(self, action, kind, resource_id):
        if self.principal.subject == "carol" and (action, kind) == ("edit", "secret"):
            raise Forbidden("You may not change this.", code="forbidden")
        return real(self, action, kind, resource_id)

    monkeypatch.setattr(Access, "require", require)
    r = decide(bot, call, card_hash=card_hash, headers=person(bot, "carol"))
    assert r.status_code == 403, r.text
    assert secrets_of(bot) == {"crm": ["env:dev"]} and proposal(bot, call).status == "open"
    assert len(audit_rows(bot, "secret.tags_change")) == 1  # only the PUT that stored the first tags


@pytest.mark.parametrize("tags", [
    ["UPPER"], ["has space"], ["x" * 70], [""], [f"k:{FAKE_VALUE}:{'z' * 80}"], [f"t{i}" for i in range(17)],
])
def test_hostile_tags_are_refused_without_echoing_them(bot, tags):
    put(bot, "crm")
    answer = ok(bot, "assess", {"operation": "secret.set_tags", "args": {"name": "crm", "tags": tags}, "why": "x"},
                call=uuid.uuid4().hex)
    assert answer["status"] == "refused" and answer["code"] == "secret_tag_invalid", answer
    assert FAKE_VALUE not in json.dumps(answer) and "UPPER" not in json.dumps(answer)
    assert bot.world.sql("SELECT count(*) FROM operation_proposals WHERE tenant_id = :t AND status = 'open'",
                         t=bot.tenant)[0][0] == 0


@pytest.mark.parametrize("args", [
    {"name": "crm", "tags": "env:prod"}, {"name": "crm", "tags": [1]}, {"name": "crm", "tags": [], "extra": 1},
    {"name": "Bad Name", "tags": []}, {"name": "crm", "tags": ["a"] * 21},
])
def test_wrong_shapes_are_invalid_arguments(bot, args):
    put(bot, "crm")
    answer = ok(bot, "assess", {"operation": "secret.set_tags", "args": args, "why": "x"}, call=uuid.uuid4().hex)
    assert answer["status"] == "refused" and answer["code"] == "invalid_arguments", answer


def test_the_same_tags_are_nothing_to_change(bot):
    put(bot, "crm", ["env:dev"])
    answer = ok(bot, "assess", {"operation": "secret.set_tags", "args": {"name": "crm", "tags": ["env:dev"]}, "why": "x"},
                call=uuid.uuid4().hex)
    assert (answer["status"], answer["code"]) == ("refused", "nothing_to_change")


def test_the_card_and_the_result_never_hold_the_value(bot):
    put(bot, "crm", ["env:dev"])
    call, card_hash = propose_tags(bot, "crm", ["env:prod"])
    assert FAKE_VALUE not in proposal(bot, call).summary
    assert decide(bot, call, card_hash=card_hash).status_code == 200
    assert FAKE_VALUE not in json.dumps(ok(bot, "result", call=call))
    scan_for_the_value(bot)


def test_cross_tenant_secret_is_not_found(bot):
    other, other_headers = bot.world.tenant_of("mallory")
    put(bot, "theirs", ["env:dev"], tenant_headers=other_headers)
    answer = ok(bot, "assess", {"operation": "secret.set_tags", "args": {"name": "theirs", "tags": ["env:prod"]}, "why": "x"},
                call=uuid.uuid4().hex)
    assert (answer["status"], answer["code"]) == ("refused", "secret_not_found"), answer
    assert secrets_of(bot, other_headers) == {"theirs": ["env:dev"]}


# ----------------------------------------------------------------------------------------------------- delete


def test_delete_is_a_tier_3_entry_with_the_confirm_field():
    entry = OPERATIONS.get("secret.delete")
    assert entry is not None and entry.tier == 3
    assert [(f.name, f.kind) for f in entry.inputs] == [("confirm", "confirm_name")]


def test_delete_is_offered_only_when_named_exactly(bot):
    put(bot, "crm")
    args = {"operation": "secret.delete", "args": {"name": "crm"}, "why": "x"}
    assert ok(bot, "assess", args, call=uuid.uuid4().hex)["code"] == "unknown_operation"
    allow(bot, "secret.*")
    assert ok(bot, "assess", args, call=uuid.uuid4().hex)["code"] == "unknown_operation"
    allow(bot, "secret.delete")
    assert ok(bot, "assess", args, call=uuid.uuid4().hex)["status"] == "card"


def test_delete_needs_the_typed_name(bot):
    put(bot, "crm")
    call, card_hash = propose_delete(bot, "crm")
    r = decide(bot, call, card_hash=card_hash)  # no input at all
    assert r.status_code == 422 and r.json()["code"] == "input_required", r.text
    with bot.world.rest() as c:
        r = c.post(f"/runs/{bot.run_id}/tool-approvals/{call}/approve",
                   json={"card_hash": card_hash, "inputs": {"confirm": "crn"}}, headers=bot.headers)
    assert r.status_code == 422 and r.json()["code"] == "input_invalid", r.text
    assert FAKE_VALUE not in r.text
    assert proposal(bot, call).status == "open" and "crm" in secrets_of(bot)


def approve_with_name(bot, call: str, card_hash: str, name: str, headers=None):
    with bot.world.rest() as c:
        return c.post(f"/runs/{bot.run_id}/tool-approvals/{call}/approve",
                      json={"card_hash": card_hash, "inputs": {"confirm": name}}, headers=headers or bot.headers)


def test_delete_removes_the_secret_in_the_approvers_request(bot):
    put(bot, "crm", ["env:dev"])
    call, card_hash = propose_delete(bot, "crm")
    r = approve_with_name(bot, call, card_hash, "crm")
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert secrets_of(bot) == {}
    ((actor, *_),) = audit_rows(bot, "operation.secret.delete")
    assert actor == "alice"
    scan_for_the_value(bot)


def test_a_use_that_appears_after_the_card_is_changed_since_card(bot):
    put(bot, "crm")
    call, card_hash = propose_delete(bot, "crm")
    use_it(bot, "crm")
    r = approve_with_name(bot, call, card_hash, "crm")
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert "crm" in secrets_of(bot)


def test_a_secret_in_use_by_a_server_or_trigger_fails_with_secret_in_use_and_loses_nothing(bot, monkeypatch):
    """The service refuses while a managed server or a webhook trigger uses it; the entry reports that code."""
    from eap_api.services.secrets import SecretInUse, SecretService

    put(bot, "crm")
    call, card_hash = propose_delete(bot, "crm")
    monkeypatch.setattr(SecretService, "delete", lambda self, tenant, name: (_ for _ in ()).throw(
        SecretInUse([{"server_id": "s1", "name": "Files"}])))
    r = approve_with_name(bot, call, card_hash, "crm")
    assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text
    assert r.json()["operation"]["code"] == "secret_in_use"
    monkeypatch.undo()
    assert "crm" in secrets_of(bot)


def test_the_card_lists_uses_the_proposer_may_read_and_counts_the_rest(bot):
    put(bot, "crm")
    use_it(bot, "crm")
    call, _ = propose_delete(bot, "crm")
    summary = proposal(bot, call).summary
    assert "uses it" in summary and "fail when they use it" in summary and "cannot be undone" in summary
    assert "cannot see" not in summary  # the proposer reads everything here
    assert FAKE_VALUE not in summary


def test_the_card_counts_uses_the_proposer_may_not_read(bot, monkeypatch):
    from eap_api.services.secret_usages import SecretUsageService

    put(bot, "crm")
    use_it(bot, "crm")
    real = SecretUsageService.facts

    def hiding(self, tenant_id, name, **kw):
        return {**real(self, tenant_id, name, **kw), "used_by": []}

    monkeypatch.setattr(SecretUsageService, "facts", hiding)
    call, _ = propose_delete(bot, "crm")
    assert "1 more use you cannot see" in proposal(bot, call).summary


def test_the_oauth_client_secret_is_refused_with_its_code(bot):
    put(bot, "client-key")
    with bot.world.rest() as c:
        r = c.put("/oauth-clients/google", json={"client_id": "cid", "client_secret_ref": "secret:client-key"},
                  headers=bot.headers)
    assert r.status_code in (200, 201), r.text
    call, card_hash = propose_delete(bot, "client-key")
    assert "OAuth client" in proposal(bot, call).summary or "oauth" in proposal(bot, call).summary.lower()
    r = approve_with_name(bot, call, card_hash, "client-key")
    assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text
    assert r.json()["operation"]["code"] == "secret_in_use"
    assert "client-key" in secrets_of(bot)


def test_only_the_interactive_person_the_run_acts_for_may_approve(bot):
    put(bot, "crm")
    call, card_hash = propose_delete(bot, "crm")
    r = approve_with_name(bot, call, card_hash, "crm", headers=person(bot, "bob"))
    assert r.status_code == 403 and r.json()["code"] == "tier3_needs_person", r.text
    assert "crm" in secrets_of(bot) and proposal(bot, call).status == "open"


def test_a_hidden_secret_is_not_found_for_the_proposer(bot, monkeypatch):
    from eap_api.services.access import Access
    from eap_api.services.errors import NotFound

    put(bot, "crm")
    real = Access.require

    def require(self, action, kind, resource_id):
        if (action, kind, resource_id) == ("read", "secret", "crm") and self.principal.kind != "user":
            raise NotFound("secret not found")
        return real(self, action, kind, resource_id)

    monkeypatch.setattr(Access, "require", require)
    allow(bot, "secret.delete")
    answer = ok(bot, "assess", {"operation": "secret.delete", "args": {"name": "crm"}, "why": "x"}, call=uuid.uuid4().hex)
    assert answer["status"] == "refused" and "crm" not in json.dumps(answer.get("summary", "")), answer


def test_a_secret_a_connection_names_is_said_on_the_card_and_is_not_deleted(bot):
    put(bot, "crm")
    with bot.world.rest() as c:
        r = c.post("/settings/connections", headers=bot.headers, json={
            "name": "Repo", "kind": "api_token", "config": {"provider": "github"}, "credential_refs": {"token": "secret:crm"}})
    assert r.status_code == 201, r.text
    try:
        call, card_hash = propose_delete(bot, "crm")
        assert "the platform refuses to delete it" in proposal(bot, call).summary
        r = approve_with_name(bot, call, card_hash, "crm")
        assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text
        assert r.json()["operation"]["code"] == "secret_in_use"
        assert "crm" in secrets_of(bot)
    finally:
        with bot.world.app.state.database_engine.begin() as conn:
            delete_tenant_rows(conn, bot.tenant, "settings_connections")
