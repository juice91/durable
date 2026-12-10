"""`webhook.enable` and `webhook.update` (tier 3) as operation cards: what the card says about the public door, who may
approve, what changes between the card and the approval, and what the service does as the approver."""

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
from .test_operation_approval import audit, decision_event, open_card, proposal
from .test_operations_assess import bot, clean_proposals, ok  # noqa: F401 - fixtures

pytestmark = requires_pg

BASE = "https://hooks.example.test"
FAKE_SECRET = "fake-webhook-secret-marker-90ab17"
SCHEMA = {"type": "object", "required": ["repository"],
          "properties": {"repository": {"type": "object", "properties": {"full_name": {"type": "string"}}}}}
INPUT_MAP = {"repo": {"$pointer": "/repository/full_name"}}


@pytest.fixture(autouse=True)
def _hooks(monkeypatch, world):  # noqa: F811
    monkeypatch.setenv("EAP_WEBHOOK_BASE_URL", BASE)
    monkeypatch.setenv("EAP_WEBHOOKS_ENABLED", "true")
    yield
    with world.app.state.database_engine.begin() as conn:
        for tenant in world.tenants:
            delete_tenant_rows(
                conn, tenant, "webhook_deliveries", "webhook_trigger_events", "webhook_triggers", "tenant_secrets",
                "workflow_versions", "workflows", "audit_log")


def workflow(bot) -> str:
    spec = {"name": "Repo push", "input_schema": {"type": "object", "properties": {"repo": {"type": "string"}}},
            "start": "now", "steps": [{"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}]}
    with bot.world.rest() as c:
        r = c.post("/workflows", json={"spec": spec}, headers=bot.headers)
        assert r.status_code == 201, r.text
        wid = r.json()["id"]
        assert c.post(f"/workflows/{wid}/versions", headers=bot.headers).status_code == 201
    return wid


def trigger(bot, wid: str | None = None, **over) -> dict:
    wid = wid or workflow(bot)
    with bot.world.rest() as c:
        assert c.put("/secrets/hook-secret", json={"value": FAKE_SECRET}, headers=bot.headers).status_code == 200
        body = {"name": f"trig-{uuid.uuid4().hex[:6]}", "workflow_id": wid, "version": 1, "preset": "github",
                "secrets": ["secret:hook-secret"], "actions": {"start": {"payload_schema": SCHEMA, "input_map": INPUT_MAP}}} | over
        r = c.post("/webhook-triggers", json=body, headers=bot.headers)
    assert r.status_code == 201, r.text
    return r.json()


def get(bot, trigger_id: str) -> dict:
    with bot.world.rest() as c:
        return c.get(f"/webhook-triggers/{trigger_id}", headers=bot.headers).json()


def patch(bot, trigger_id: str, body: dict, **headers):
    with bot.world.rest() as c:
        return c.patch(f"/webhook-triggers/{trigger_id}", json=body, headers={**bot.headers, **headers})


def enable_it(bot, t: dict) -> dict:
    with bot.world.rest() as c:
        r = c.post(f"/webhook-triggers/{t['id']}/enable", json={"config_hash": t["config_hash"], "confirm": True},
                   headers=bot.headers)
    assert r.status_code == 200, r.text
    return r.json()


def events(bot, trigger_id: str) -> list[str]:
    with bot.world.rest() as c:
        return [e["kind"] for e in c.get(f"/webhook-triggers/{trigger_id}/events", headers=bot.headers).json()["items"]]


def card_for(bot, operation: str, args: dict):
    allow(bot, "webhook.enable", "webhook.update")
    return open_card(bot, operation, args)


def approve(bot, call: str, card_hash: str, name: str, headers=None):
    with bot.world.rest() as c:
        return c.post(f"/runs/{bot.run_id}/tool-approvals/{call}/approve",
                      json={"card_hash": card_hash, "inputs": {"confirm": name}}, headers=headers or bot.headers)


def assess(bot, operation: str, args: dict) -> dict:
    allow(bot, "webhook.enable", "webhook.update")
    return ok(bot, "assess", {"operation": operation, "args": args, "why": "x"}, call=uuid.uuid4().hex)


def no_secret_value_anywhere(bot) -> None:
    for table in ("operation_proposals", "audit_log", "webhook_trigger_events", "execution_events"):
        rows = bot.world.sql(f"SELECT CAST(t AS text) FROM {table} t WHERE tenant_id = :t", t=bot.tenant)
        assert not [r for r in rows if FAKE_SECRET in r[0]], table


# ------------------------------------------------------------------------------------------------------ enable


def test_card_says_what_the_public_door_does(bot):
    t = trigger(bot)
    call, _ = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    row = proposal(bot, call)
    summary = row.summary
    assert row.tier == 3 and f"Enable webhook trigger '{t['name']}'" in summary
    assert "opens a public URL" in summary and "workflow 'Repo push'" in summary and "version 1" in summary
    assert "github" in summary and "'hook-secret'" in summary and FAKE_SECRET not in summary
    assert "/repository/full_name" in summary and "full_name" in summary  # the schema and the input map
    assert "60 deliveries a minute" in summary and "300 seconds" in summary
    assert "Type the name to confirm" in summary or "name" in summary.lower()
    assert [(f["name"], f["kind"]) for f in row.card["inputs"]] == [("confirm", "confirm_name")]
    assert get(bot, t["id"])["status"] == "disabled"


def test_a_trigger_that_follows_latest_is_warned_about(bot):
    t = trigger(bot, version="latest")
    call, _ = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    assert "latest published version" in proposal(bot, call).summary


def test_enable_runs_as_the_approver_with_the_shown_hash(bot):
    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    r = approve(bot, call, card_hash, t["name"])
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    now = get(bot, t["id"])
    assert now["status"] == "enabled" and now["enabled_by"] == "user:alice" and now["approved"] is True
    assert "enabled" in events(bot, t["id"])
    assert ("operation.webhook.enable", "success") in {(a, o) for a, o, *_ in audit(bot)}
    no_secret_value_anywhere(bot)


def test_the_wrong_name_enables_nothing(bot):
    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    r = approve(bot, call, card_hash, "not-the-name")
    assert r.status_code == 422 and r.json()["code"] == "input_invalid", r.text
    assert get(bot, t["id"])["status"] == "disabled" and proposal(bot, call).status == "open"


def test_trigger_edited_after_the_card_is_changed_since_card_and_stays_disabled(bot):
    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    assert patch(bot, t["id"], {"tolerance_seconds": 120}).status_code == 200
    r = approve(bot, call, card_hash, t["name"])
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert get(bot, t["id"])["status"] == "disabled" and proposal(bot, call).status == "stale"


def test_the_service_still_refuses_a_race_with_config_hash_mismatch(bot, monkeypatch):
    """A change that lands between the approval's checks and its write: the service holds the hash the card showed."""
    from eap_api.services.webhook_triggers import WebhookTriggerService

    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    real = WebhookTriggerService.enable

    def racing(self, tenant_id, actor, trigger_id, **kw):
        assert patch(bot, t["id"], {"tolerance_seconds": 180}).status_code == 200
        return real(self, tenant_id, actor, trigger_id, **kw)

    monkeypatch.setattr(WebhookTriggerService, "enable", racing)
    r = approve(bot, call, card_hash, t["name"])
    assert r.status_code == 200 and r.json()["operation"]["status"] == "failed", r.text
    assert r.json()["operation"]["code"] == "config_hash_mismatch"
    assert get(bot, t["id"])["status"] == "disabled"


def test_a_trigger_with_a_secret_needs_an_admin_approver(bot, monkeypatch):
    from eap_api.services.access import Access

    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    real = Access.allowed

    def allowed(self, action, kind, resource_id):
        return False if action == "grant_use" and self.principal.kind == "user" else real(self, action, kind, resource_id)

    monkeypatch.setattr(Access, "allowed", allowed)
    r = approve(bot, call, card_hash, t["name"])
    assert r.status_code == 403 and r.json()["code"] == "grant_approval_required", r.text
    assert get(bot, t["id"])["status"] == "disabled" and proposal(bot, call).status == "open"
    assert decision_event(bot, call) is None


def test_pending_enable_can_be_approved(bot):
    t = trigger(bot)
    with bot.world.rest() as c:
        assert c.post(f"/webhook-triggers/{t['id']}/enable-request", headers=bot.headers).json()["status"] == "pending_enable"
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    assert approve(bot, call, card_hash, t["name"]).status_code == 200
    assert get(bot, t["id"])["status"] == "enabled"


def test_archived_and_already_enabled_are_refused_without_a_card(bot):
    t = trigger(bot)
    enable_it(bot, t)
    answer = assess(bot, "webhook.enable", {"trigger_id": t["id"]})
    assert (answer["status"], answer["code"]) == ("refused", "already_enabled")
    other = trigger(bot)
    with bot.world.rest() as c:
        assert c.post(f"/webhook-triggers/{other['id']}/archive", headers=bot.headers).status_code == 200
    answer = assess(bot, "webhook.enable", {"trigger_id": other["id"]})
    assert (answer["status"], answer["code"]) == ("refused", "webhook_trigger_archived")
    assert bot.world.sql("SELECT count(*) FROM operation_proposals WHERE tenant_id = :t AND status = 'open'",
                         t=bot.tenant)[0][0] == 0


def test_a_withdrawn_secret_is_refused_at_assess_and_stale_at_approval(bot):
    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    bot.world.sql("DELETE FROM tenant_secrets WHERE tenant_id = :t", t=bot.tenant)
    r = approve(bot, call, card_hash, t["name"])
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert get(bot, t["id"])["status"] == "disabled"
    answer = assess(bot, "webhook.enable", {"trigger_id": t["id"]})
    assert (answer["status"], answer["code"]) == ("refused", "secret_not_found")


def test_a_withdrawn_workflow_is_stale_at_approval_and_refused_at_assess(bot):
    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    with bot.world.rest() as c:
        assert c.post(f"/workflows/{t['workflow_id']}/archive", headers=bot.headers).status_code in (200, 204)
    r = approve(bot, call, card_hash, t["name"])
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert get(bot, t["id"])["status"] == "disabled"
    assert assess(bot, "webhook.enable", {"trigger_id": t["id"]})["status"] == "refused"


def test_approver_without_edit_gets_403(bot, monkeypatch):
    from eap_api.services.access import Access

    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    real = Access.require

    def require(self, action, kind, resource_id):
        if self.principal.kind == "user" and (action, kind) == ("edit", "workflow"):
            raise Forbidden("You may not change this.", code="forbidden")
        return real(self, action, kind, resource_id)

    monkeypatch.setattr(Access, "require", require)
    r = approve(bot, call, card_hash, t["name"])
    assert r.status_code == 403, r.text
    assert get(bot, t["id"])["status"] == "disabled" and proposal(bot, call).status == "open"


def test_cross_tenant_not_found(bot):
    other_bot_tenant, other_headers = bot.world.tenant_of("mallory")
    wid = None
    with bot.world.rest() as c:
        spec = {"name": "Other", "input_schema": {"type": "object"}, "start": "now",
                "steps": [{"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}]}
        wid = c.post("/workflows", json={"spec": spec}, headers=other_headers).json()["id"]
        c.post(f"/workflows/{wid}/versions", headers=other_headers)
        c.put("/secrets/hook-secret", json={"value": FAKE_SECRET}, headers=other_headers)
        made = c.post("/webhook-triggers", json={
            "name": "theirs", "workflow_id": wid, "version": 1, "preset": "github", "secrets": ["secret:hook-secret"],
            "actions": {"start": {"payload_schema": SCHEMA, "input_map": INPUT_MAP}}}, headers=other_headers).json()
    for operation, args in (("webhook.enable", {"trigger_id": made["id"]}),
                            ("webhook.update", {"trigger_id": made["id"], "changes": {"description": "x"}})):
        answer = assess(bot, operation, args)
        assert (answer["status"], answer["code"]) == ("refused", "webhook_trigger_not_found"), answer
    assert other_bot_tenant


# ------------------------------------------------------------------------------------------------------ update


def test_update_shows_the_diff_masked_and_bounded(bot):
    t = trigger(bot)
    long_text = "word " * 99
    call, _ = card_for(bot, "webhook.update", {"trigger_id": t["id"], "changes": {
        "description": long_text, "limits": {"rate_per_minute": 10}, "version": "latest"}})
    row = proposal(bot, call)
    changes = {c["path"]: c for c in row.card["changes"]}
    assert set(changes) == {"description", "limits", "version"}
    assert len(changes["description"]["after"]) <= 500 and changes["version"]["before"] == "1"
    assert changes["version"]["after"] == "latest" and '"rate_per_minute":10' in changes["limits"]["after"].replace(" ", "")
    assert row.tier == 3 and FAKE_SECRET not in row.summary
    assert get(bot, t["id"])["description"] == ""  # nothing changed yet


def test_a_grant_change_returns_the_trigger_to_disabled_and_the_card_said_so(bot):
    t = enable_it(bot, trigger(bot))
    call, card_hash = card_for(bot, "webhook.update", {"trigger_id": t["id"], "changes": {"tolerance_seconds": 120}})
    assert "returns to disabled" in proposal(bot, call).summary
    r = approve(bot, call, card_hash, t["name"])
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    now = get(bot, t["id"])
    assert now["status"] == "disabled" and now["tolerance_seconds"] == 120 and now["approved"] is False
    assert ("operation.webhook.update", "success") in {(a, o) for a, o, *_ in audit(bot)}


def test_a_name_change_keeps_an_enabled_trigger_enabled(bot):
    t = enable_it(bot, trigger(bot))
    call, card_hash = card_for(bot, "webhook.update", {"trigger_id": t["id"], "changes": {"name": "renamed-trigger"}})
    assert "does not change what it grants" in proposal(bot, call).summary
    assert approve(bot, call, card_hash, t["name"]).status_code == 200
    now = get(bot, t["id"])
    assert now["name"] == "renamed-trigger" and now["status"] == "enabled"


def test_a_stale_revision_is_changed_since_card(bot):
    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.update", {"trigger_id": t["id"], "changes": {"description": "from the bot"}})
    assert patch(bot, t["id"], {"description": "from a person"}).status_code == 200
    r = approve(bot, call, card_hash, t["name"])
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert get(bot, t["id"])["description"] == "from a person"


def test_the_service_refuses_what_update_refuses_before_a_card_is_written(bot):
    t = trigger(bot)
    for changes in ({"tolerance_seconds": 5}, {"name": "bad name"}, {"version": 99}, {"limits": {"rate_per_minute": 0}}):
        answer = assess(bot, "webhook.update", {"trigger_id": t["id"], "changes": changes})
        assert answer["status"] == "refused", (changes, answer)
    for changes in ({}, {"workflow_id": str(uuid.uuid4())}, {"description": None}):
        answer = assess(bot, "webhook.update", {"trigger_id": t["id"], "changes": changes})
        assert (answer["status"], answer["code"]) == ("refused", "invalid_arguments"), (changes, answer)
    same = assess(bot, "webhook.update", {"trigger_id": t["id"], "changes": {"tolerance_seconds": 300}})
    assert (same["status"], same["code"]) == ("refused", "nothing_to_change")


# ------------------------------------------------------------------------------------------------------ both


def test_both_are_tier_3_with_a_confirm_name_and_one_hour(bot):
    for op_id in ("webhook.enable", "webhook.update"):
        entry = OPERATIONS.get(op_id)
        assert entry is not None and entry.tier == 3
        assert [(f.name, f.kind) for f in entry.inputs] == [("confirm", "confirm_name")]
    t = trigger(bot)
    call, _ = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    row = proposal(bot, call)
    assert (row.expires_at - row.created_at).total_seconds() <= 3600 + 5


def test_only_the_interactive_person_the_run_acts_for_may_approve(bot):
    from .test_operation_approval import person

    t = trigger(bot)
    call, card_hash = card_for(bot, "webhook.enable", {"trigger_id": t["id"]})
    r = approve(bot, call, card_hash, t["name"], headers=person(bot, "bob"))
    assert r.status_code == 403 and r.json()["code"] == "tier3_needs_person", r.text
    assert get(bot, t["id"])["status"] == "disabled"
