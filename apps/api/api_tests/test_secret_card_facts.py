"""A secret card says when it replaces an existing secret and who uses it, and the approval is bound to that fact
(studio-operations-as-cards, gap G4, the platform half). A client that renders the masked field itself reads
`GET /secrets/{name}/usages` (404 `secret_not_found`: the name is free) and may store with `create_only`.

Names and facts only: no test value may appear in a card, an event, a response or a log."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from eap_run_store.secrets import SecretStore

from .run_helpers import requires_pg
from .test_approvals_api import add_tool_wait
from .test_iam_p2b_wave1 import API, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401 - fixture
from .test_secret_usages_api import (  # noqa: F401 - fixtures
    FAKE_VALUE, Hiding, _agent, _env, _http, _publish, _secret, _spec, _workflow, world,
)

pytestmark = requires_pg


def approvals(w: World, user: str = "ann", status: str = "pending") -> list[dict]:
    r = w.client.get(f"{API}/approvals", params={"status": status}, headers=w.h(user))
    assert r.status_code == 200, r.text
    assert FAKE_VALUE not in r.text
    return r.json()["items"]


def card(w: World, name: str, *, exists: bool, purpose: str = "post to the feed") -> tuple[uuid.UUID, str]:
    """A run waiting on a `secrets.request` card for `name`, written as the worker's begin step writes it. Returns
    (run id, tool call id)."""
    agent_id = _agent(w)
    _publish(w, agent_id, "agents")
    run_store, _events = w.app.state.run_stores
    run_id = uuid.uuid4()
    run_store.create_run(w.tenant, uuid.UUID(agent_id), 1, "hi", run_id)
    assert run_store.mark_running(w.tenant, run_id)
    call_id = f"call_{uuid.uuid4().hex[:8]}"
    summary = f"Store a secret named '{name}' for: {purpose}."
    if exists:
        summary += f" This replaces the existing secret '{name}': what uses it gets the new value."
    _, event_log = w.app.state.run_stores
    event_log.append_approval_waiting(w.tenant, run_id, "tool", call_id, {
        "tool_call_id": call_id, "tool_name": "secrets__request", "args": {"name": name, "purpose": purpose},
        "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), "workflow_id": str(run_id),
        "summary": summary, "secret": {"name": name, "exists": exists},
    })
    return run_id, call_id


def uses(w: World, secret: str, name: str) -> str:
    """A workflow whose steps use the secret (a mention in prose is no use); its id."""
    return _workflow(w, _spec(_http("post", headers={"Authorization": f"secret:{secret}"}), name=name))


def approve(w: World, run_id: uuid.UUID, call_id: str, user: str = "ann"):
    return w.client.post(f"{API}/runs/{run_id}/tool-approvals/{call_id}/approve", json={}, headers=w.h(user))


# ------------------------------------------------------------------------------------------------ the store


def test_create_only_never_replaces_a_secret_that_exists(world: World):
    _secret(world, "taken")
    before = {s["name"]: s for s in world.client.get(f"{API}/secrets", headers=world.h("ann")).json()}["taken"]
    refused = world.client.put(
        f"{API}/secrets/taken", json={"value": "FAKE-replacement-value-0002", "create_only": True}, headers=world.h("ann"))
    assert refused.status_code == 409 and refused.json()["code"] == "secret_name_taken", refused.text
    assert "FAKE-replacement" not in refused.text
    after = {s["name"]: s for s in world.client.get(f"{API}/secrets", headers=world.h("ann")).json()}["taken"]
    assert after == before  # not replaced: the value's `updated_at` did not move
    stored = SecretStore(world.app.state.database_engine, _ring()).resolve(world.tenant, "taken")
    assert stored == FAKE_VALUE

    made = world.client.put(
        f"{API}/secrets/brand-new", json={"value": FAKE_VALUE, "tags": ["x:y"], "create_only": True}, headers=world.h("ann"))
    assert made.status_code == 200, made.text
    listed = {s["name"]: s for s in world.client.get(f"{API}/secrets", headers=world.h("ann")).json()}
    assert listed["brand-new"]["tags"] == ["x:y"]
    again = world.client.put(f"{API}/secrets/brand-new", json={"value": FAKE_VALUE, "create_only": True}, headers=world.h("ann"))
    assert again.status_code == 409


def _ring():
    from eap_secrets import load_keyring

    return load_keyring()


# ---------------------------------------------------------------------------------------------- the card


def test_a_card_for_an_existing_secret_says_it_replaces_it_and_who_uses_it(world: World):
    _secret(world, "bluesky-token")
    poster = uses(world, "bluesky-token", "Poster")
    run_id, call_id = card(world, "bluesky-token", exists=True)
    (item,) = [i for i in approvals(world) if i["tool_call_id"] == call_id]
    assert item["secret"] == {
        "name": "bluesky-token", "replaces": True,
        "used_by": [{"kind": "workflow", "id": poster, "name": "Poster", "archived": False}],
    }
    assert "replaces the existing secret 'bluesky-token'" in item["summary"]
    assert "Used by: workflow 'Poster'." in item["summary"]
    one = world.client.get(f"{API}/approvals/{run_id}/tool/{call_id}", headers=world.h("ann")).json()
    assert one["secret"] == item["secret"]


def test_a_card_for_a_new_name_does_not_say_it_replaces_anything(world: World):
    uses(world, "other-token", "Poster")
    _, call_id = card(world, "fresh-token", exists=False)
    (item,) = [i for i in approvals(world) if i["tool_call_id"] == call_id]
    assert item["secret"] == {"name": "fresh-token", "replaces": False, "used_by": []}
    assert "replaces" not in item["summary"] and "Used by" not in item["summary"]


def test_who_uses_the_secret_is_listed_as_the_viewer_may_read_it(world: World):
    _secret(world, "bluesky-token")
    private = uses(world, "bluesky-token", "Private poster")
    shown = uses(world, "bluesky-token", "Shared poster")
    run_id, call_id = card(world, "bluesky-token", exists=True)
    world.use(Hiding(hidden={("workflow", private)}))
    r = world.client.get(f"{API}/approvals/{run_id}/tool/{call_id}", headers=world.h("ann"))
    assert r.status_code == 200, r.text
    item = r.json()
    assert item["secret"]["replaces"] is True  # says it replaces; names only what this viewer may read
    assert [u["id"] for u in item["secret"]["used_by"]] == [shown]
    assert "Private poster" not in str(item)


def test_other_cards_carry_no_secret_facts(world: World):
    agent_id = _agent(world)
    _publish(world, agent_id, "agents")
    run_store, _ = world.app.state.run_stores
    run_id = uuid.uuid4()
    run_store.create_run(world.tenant, uuid.UUID(agent_id), 1, "hi", run_id)
    run_store.mark_running(world.tenant, run_id)
    add_tool_wait(world.app, world.tenant, run_id, "call_x", "send_email", {"to": "x"})
    (item,) = approvals(world)
    assert "secret" not in item


# --------------------------------------------------------------------------------------- bound to the fact


def test_a_secret_stored_by_someone_else_after_a_new_card_makes_the_approval_ask_again(world: World, caplog):
    run_id, call_id = card(world, "fresh-token", exists=False)
    _secret(world, "fresh-token", user="bob")  # created between the card and its approval
    with caplog.at_level(logging.DEBUG):
        refused = approve(world, run_id, call_id, "ann")
    assert refused.status_code == 409 and refused.json()["code"] == "secret_changed_since_card", refused.text
    assert FAKE_VALUE not in refused.text and FAKE_VALUE not in caplog.text
    assert [i for i in approvals(world) if i["tool_call_id"] == call_id] == []  # the card is closed
    (decided,) = [i for i in approvals(world, status="decided") if i["tool_call_id"] == call_id]
    assert decided["decision"] == "denied" and decided["decided_by"] == "system"
    with world.app.state.database_engine.connect() as conn:  # the run reads why, and what the new card will say
        data = conn.execute(
            text("SELECT data::text FROM execution_events WHERE run_id = :r AND event_key = :k"),
            {"r": str(run_id), "k": f"tool:{call_id}:approval:decision"}).scalar_one()
    assert "stored by someone else" in data and "replaces the secret" in data and FAKE_VALUE not in data


def test_the_approver_storing_the_value_of_a_new_card_is_not_a_change(world: World):
    run_id, call_id = card(world, "fresh-token", exists=False)
    _secret(world, "fresh-token", user="ann")  # the masked field stores it, then approves
    assert approve(world, run_id, call_id, "ann").status_code == 200


def test_a_card_that_said_it_replaces_approves_whoever_stored_the_secret(world: World):
    _secret(world, "taken", user="bob")
    run_id, call_id = card(world, "taken", exists=True)
    assert approve(world, run_id, call_id, "ann").status_code == 200


def test_a_new_card_approved_with_nothing_stored_is_left_to_the_tool(world: World):
    run_id, call_id = card(world, "fresh-token", exists=False)
    assert approve(world, run_id, call_id, "ann").status_code == 200


def test_no_value_reaches_an_event_a_card_or_a_log(world: World, caplog):
    with caplog.at_level(logging.DEBUG):
        _secret(world, "bluesky-token")
        run_id, call_id = card(world, "bluesky-token", exists=True)
        approvals(world)
        world.client.get(f"{API}/secrets/bluesky-token/usages", headers=world.h("ann"))
        assert approve(world, run_id, call_id).status_code == 200
    with world.app.state.database_engine.connect() as conn:
        events = conn.execute(
            text("SELECT data::text FROM execution_events WHERE tenant_id = :t"), {"t": world.tenant}).scalars().all()
    assert events and not any(FAKE_VALUE in e for e in events)
    assert FAKE_VALUE not in caplog.text
