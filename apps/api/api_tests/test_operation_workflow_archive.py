"""`workflow.archive` (design: "Studio operations as cards", phase 1 operations): a Bot proposes archiving a workflow; the
card names the schedules it pauses and the workflows that call it; approving archives it as the approver."""

from __future__ import annotations

import asyncio
import json
import uuid

from eap_iam import Grant, ResourceRef
from eap_schemas.operations import Card

from .conftest import get_auth_header
from .mcp_control_helpers import secrets_key, world  # noqa: F401 - fixtures
from .run_helpers import requires_pg
from .test_agent_workflows import cleanup, use_openfga  # noqa: F401 - fixtures
from .test_operation_approval import audit, decide, decision_event, proposal, result_for_the_run, wait_for_approval
from .test_operations_assess import bot, clean_proposals, ok  # noqa: F401 - fixtures

pytestmark = requires_pg

ARCHIVE = "workflow.archive"


def make_workflow(bot, name: str = "Nightly digest", *, calls: str | None = None) -> str:  # noqa: F811
    """A published workflow (one that reads the clock), or one that runs the workflow `calls`."""
    step = (
        {"id": "call", "type": "workflow", "workflow_id": calls, "input": {}} if calls
        else {"id": "now", "type": "tool", "tool_id": "clock.now", "input": {}}
    )
    spec = {"name": name, "input_schema": {"type": "object"}, "start": step["id"], "steps": [step]}
    with bot.world.rest() as c:
        made = c.post("/workflows", json={"spec": spec}, headers=bot.headers)
        assert made.status_code == 201, made.text
        wid = made.json()["id"]
        published = c.post(f"/workflows/{wid}/versions", headers=bot.headers)
        assert published.status_code == 201, published.text
    return wid


def add_schedule(bot, wid: str, name: str, cron: str = "0 3 * * *") -> str:  # noqa: F811
    with bot.world.rest() as c:
        made = c.post(f"/workflows/{wid}/schedules", json={"name": name, "cron": cron, "input": {}}, headers=bot.headers)
        assert made.status_code in (200, 201), made.text
        return made.json()["id"]


def add_run(bot, wid: str, status: str) -> None:  # noqa: F811
    bot.world.sql(
        "INSERT INTO runs (id, tenant_id, kind, workflow_id, workflow_version, status, input, created_at, updated_at)"
        " VALUES (:id, :t, 'workflow', :w, 1, :s, '{}', now(), now())",
        id=str(uuid.uuid4()), t=bot.tenant, w=wid, s=status)


def propose(bot, wid: str, *, why: str = "Nobody uses it any more."):  # noqa: F811
    call = uuid.uuid4().hex
    return call, ok(bot, "assess", {"operation": ARCHIVE, "args": {"workflow_id": wid}, "why": why}, call=call)


def card(bot, wid: str):  # noqa: F811
    call, answer = propose(bot, wid)
    assert answer["status"] == "card", answer
    wait_for_approval(bot, call, answer["summary"])
    return call, answer["card_hash"]


def workflow(bot, wid: str) -> dict:  # noqa: F811
    with bot.world.rest() as c:
        return c.get(f"/workflows/{wid}", headers=bot.headers).json()


def schedules_active(bot, wid: str) -> dict[str, bool]:  # noqa: F811
    return {r[0]: r[1] for r in bot.world.sql("SELECT name, active FROM workflow_schedules WHERE workflow_id = :w", w=wid)}


def test_card_names_the_schedules_it_pauses_and_the_callers(bot):  # noqa: F811
    wid = make_workflow(bot)
    add_schedule(bot, wid, "morning")
    add_schedule(bot, wid, "evening", "0 18 * * *")
    make_workflow(bot, "Weekly report", calls=wid)
    call, answer = propose(bot, wid)
    assert answer["status"] == "card", answer
    stored = Card.model_validate(proposal(bot, call).card)
    assert stored.operation == ARCHIVE and stored.tier == 2
    assert stored.title == "Archive workflow 'Nightly digest'"
    assert (stored.target.kind, stored.target.id) == ("workflow", wid)
    assert "pauses 2 active schedules" in stored.effects
    assert "pauses schedule 'morning'" in stored.effects and "pauses schedule 'evening'" in stored.effects
    assert "refuses new runs and new schedules" in stored.effects
    assert "cannot be published or restored until unarchived" in stored.effects
    assert "1 published workflow calls it" in stored.effects and "called by 'Weekly report'" in stored.effects
    assert stored.warnings == () and stored.undo == "unarchive it in Studio"
    assert stored.needs == ("archive on the workflow",)
    assert "pauses schedule 'morning'" in answer["summary"] and "Undo: unarchive it in Studio" in answer["summary"]


def test_at_most_eight_schedules_are_named(bot):  # noqa: F811
    wid = make_workflow(bot)
    for i in range(10):
        add_schedule(bot, wid, f"job {i}", f"{i} 3 * * *")
    call, _ = propose(bot, wid)
    stored = Card.model_validate(proposal(bot, call).card)
    assert "pauses 10 active schedules" in stored.effects and "and 2 more schedules" in stored.effects
    assert sum(1 for e in stored.effects if e.startswith("pauses schedule '")) == 8


def test_archive_pauses_schedules_in_the_approvers_request(bot):  # noqa: F811
    wid = make_workflow(bot)
    add_schedule(bot, wid, "morning")
    call, card_hash = card(bot, wid)
    r = decide(bot, call, card_hash=card_hash, headers=get_auth_header(bot.tenant, "bob"))
    assert r.status_code == 200 and r.json()["operation"]["status"] == "succeeded", r.text
    assert r.json()["operation"]["ids"] == {"workflow_id": wid}
    assert workflow(bot, wid)["archived"] is True
    assert schedules_active(bot, wid) == {"morning": False}
    assert [a for a in audit(bot) if a[0] == f"operation.{ARCHIVE}"][-1][:3] == (f"operation.{ARCHIVE}", "success", "bob")
    assert "1 schedule is paused" in result_for_the_run(bot, call)["message"]


def test_a_schedule_added_after_the_card_is_changed_since_card(bot):  # noqa: F811
    wid = make_workflow(bot)
    add_schedule(bot, wid, "morning")
    call, card_hash = card(bot, wid)
    add_schedule(bot, wid, "surprise", "5 5 * * *")  # the card did not name this one
    r = decide(bot, call, card_hash=card_hash)
    assert r.status_code == 409 and r.json()["code"] == "changed_since_card", r.text
    assert workflow(bot, wid)["archived"] is False and schedules_active(bot, wid) == {"morning": True, "surprise": True}
    assert proposal(bot, call).status == "stale" and decision_event(bot, call).type == "tool_denied"


def test_workflow_with_active_runs_fails_with_runs_active_and_the_card_warned(bot):  # noqa: F811
    wid = make_workflow(bot)
    add_run(bot, wid, "running")
    add_run(bot, wid, "queued")
    add_run(bot, wid, "succeeded")
    call, answer = propose(bot, wid)
    assert answer["status"] == "card", answer
    assert Card.model_validate(proposal(bot, call).card).warnings == (
        "2 runs are queued or running: the archive will be refused",)
    wait_for_approval(bot, call, answer["summary"])
    r = decide(bot, call, card_hash=answer["card_hash"])
    assert r.status_code == 200, r.text  # the approval is recorded; the change is what failed
    assert r.json()["operation"]["status"] == "failed" and r.json()["operation"]["code"] == "runs_active"
    assert workflow(bot, wid)["archived"] is False and proposal(bot, call).status == "failed"


def test_already_archived_target_is_refused_without_a_card(bot):  # noqa: F811
    wid = make_workflow(bot)
    with bot.world.rest() as c:
        assert c.post(f"/workflows/{wid}/archive", headers=bot.headers).status_code == 200
    _, answer = propose(bot, wid)
    assert (answer["status"], answer["code"]) == ("refused", "already_archived")
    _, answer = propose(bot, str(uuid.uuid4()))
    assert (answer["status"], answer["code"]) == ("refused", "not_found")
    assert bot.world.sql("SELECT count(*) FROM operation_proposals WHERE tenant_id = :t AND status = 'open'", t=bot.tenant)[0][0] == 0


def test_approver_without_archive_gets_403(world, secrets_key, cleanup):  # noqa: F811
    from .test_operations_assess import proposer

    use_openfga(world, {"alice": {"admin"}, "vic": {"viewer"}})
    bot = proposer(world, secrets_key)
    wid = make_workflow(bot)
    asyncio.run(world.app.state.iam.policy.grant(Grant("vic", "approver", ResourceRef("agent", bot.agent_id, bot.tenant))))
    call, card_hash = card(bot, wid)
    r = decide(bot, call, card_hash=card_hash, headers=get_auth_header(bot.tenant, "vic"))
    assert r.status_code in (403, 404), r.text
    assert workflow(bot, wid)["archived"] is False and proposal(bot, call).status == "open"
    assert decision_event(bot, call) is None
    assert decide(bot, call, card_hash=card_hash).status_code == 200  # alice, an admin
    assert workflow(bot, wid)["archived"] is True


def test_cross_tenant_not_found(bot, world, secrets_key, cleanup):  # noqa: F811
    from .test_operations_assess import proposer

    other = proposer(world, secrets_key)
    theirs = make_workflow(other)
    _, answer = propose(bot, theirs)
    assert (answer["status"], answer["code"]) == ("refused", "not_found")
    assert workflow(other, theirs)["archived"] is False


def test_hostile_name_is_bounded(bot):  # noqa: F811
    name = "<script>alert(1)</script> " + "n" * 70
    wid = make_workflow(bot, name)
    add_schedule(bot, wid, "<b>x</b> " + "s" * 80)
    call, answer = propose(bot, wid)
    assert answer["status"] == "card", answer
    stored = Card.model_validate(proposal(bot, call).card)
    assert "\n" not in stored.title and len(stored.title) <= 200 and len(stored.target.name) <= 100
    assert "<script>" in stored.title  # text stays text; the renderers draw it as text
    assert len(json.dumps(proposal(bot, call).card)) < 30_000 and len(answer["summary"]) < 30_000
