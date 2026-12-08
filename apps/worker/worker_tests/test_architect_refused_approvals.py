"""An approval that cannot succeed is never asked for (owner, 2026-12-04: "the system should help user to
understand it").

The Architect once saved agents with a temperature on a model that refuses one, then raised publish cards
that said "It would be refused now" and waited for a person for hours. So: a save warns about it, and a
gated call whose preflight (the dry run that words the card) finds it would be refused raises no card; the
model gets the tool error `would_be_refused` at once, with the reason and the fix.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest

from eap_run_store import ApprovalStore
from eap_schemas.approvals import WOULD_BE_REFUSED, refused_tool_error, refused_tool_message
from eap_schemas.architect import AllowlistModel, ArchitectModelSettings
from eap_worker.architect_tools import approval_preflight, publish_agent, save_agent
from worker_tests.test_architect_e2e import schema, world  # noqa: F401 - fixtures
from worker_tests.test_architect_tools import agent_spec, allowlist
from worker_tests.test_tool_approval import event_rows, wait_waiting

REFUSING = "anthropic:claude-sonnet-5-5"


@pytest.fixture(autouse=True)
def allowed_models(monkeypatch):
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*,anthropic:*")


def models():
    return allowlist(models=(
        AllowlistModel(id="test:echo", provider="test"), AllowlistModel(id=REFUSING, provider="anthropic"),
    ))


def run(coro):
    return asyncio.run(coro)


def bad_spec(slug: str):
    return agent_spec(id=slug, model=REFUSING, model_settings=ArchitectModelSettings(temperature=0.5))


def save(world, spec):  # noqa: F811
    saved = run(save_agent(world.worker.engine, world.tenant, spec, allowlist=models()))
    assert saved["status"] == "draft", saved
    return saved


# ------------------------------------------------------------------------------------ the save warns


def test_save_agent_warns_that_publishing_would_be_refused(world):  # noqa: F811
    saved = save(world, bad_spec("hot"))
    (warning,) = [w for w in saved["warnings"] if w.startswith("Publishing would be refused")]
    assert f"model '{REFUSING}' does not accept a temperature setting" in warning
    assert "save_agent again without model_settings.temperature" in warning
    assert world.agent_row("hot")["draft_spec"]["model_settings"]["temperature"] == 0.5  # drafts are free


def test_save_agent_does_not_warn_about_a_publishable_draft(world):  # noqa: F811
    saved = save(world, agent_spec(id="fine", model=REFUSING))
    assert [w for w in saved["warnings"] if "refused" in w] == []


def test_save_agent_names_a_setting_the_format_cannot_remove(world):  # noqa: F811
    """`top_p` has no field in the Architect's format, so a save keeps a person's: the fix says so."""
    save(world, agent_spec(id="kept"))
    from sqlalchemy import text

    with world.worker.engine.begin() as conn:
        conn.execute(text(
            "UPDATE agents SET draft_spec = jsonb_set(draft_spec, '{model_settings,top_p}', '0.9')"
            " WHERE tenant_id = :t AND slug = 'kept'"), {"t": world.tenant})
    saved = save(world, agent_spec(id="kept", model=REFUSING))
    (warning,) = [w for w in saved["warnings"] if w.startswith("Publishing would be refused")]
    assert "top_p" in warning and "agent editor" in warning


# ---------------------------------------------------------------------------------------- preflight


def test_preflight_says_what_would_be_refused_and_how_to_fix_it(world):  # noqa: F811
    save(world, bad_spec("hot"))
    engine = world.worker.engine
    found = approval_preflight(engine, world.tenant, "architect.publish_agent", {"id": "hot"})
    assert "It would be refused now" in found.summary
    assert found.refusal["code"] == "publish_refused"
    assert "does not accept a temperature setting" in found.refusal["message"]
    assert "model_settings.temperature" in found.refusal["fix"]

    ghost = approval_preflight(engine, world.tenant, "architect.publish_agent", {"id": "ghost"})
    assert ghost.refusal["code"] == "not_found" and ghost.refusal["fix"]

    save(world, agent_spec(id="fine"))
    assert approval_preflight(engine, world.tenant, "architect.publish_agent", {"id": "fine"}).refusal is None
    run(publish_agent(engine, world.tenant, "fine"))
    again = approval_preflight(engine, world.tenant, "architect.publish_agent", {"id": "fine"})
    assert "no changes since version 1" in again.refusal["message"]
    assert approval_preflight(engine, world.tenant, "architect.list_created_agents", {}) is None


def test_the_tool_error_is_recognised_and_a_person_s_comment_never_is():
    from eap_schemas.approvals import denial_message

    message = refused_tool_message({"code": "publish_refused", "message": "no temperature.", "fix": "Remove it."})
    error = refused_tool_error(message)
    assert error["code"] == WOULD_BE_REFUSED == "would_be_refused"
    assert "no temperature." in error["message"] and "Remove it." in error["message"]
    assert refused_tool_error(denial_message(message)) is None
    assert refused_tool_error("not json") is None and refused_tool_error({"error": {}}) is None


# --------------------------------------------------------------------------------- the run, end to end


def result_of(world, run_id: str, call_id: str) -> dict:  # noqa: F811
    (data,) = [d for _s, key, _t, d in event_rows(world.worker.engine, uuid.UUID(run_id))
               if key == f"tool:{call_id}:result"]
    return data


def call_ids(world, run_id: str) -> list[str]:  # noqa: F811
    return [d["tool_call_id"] for _s, _k, type_, d in event_rows(world.worker.engine, uuid.UUID(run_id))
            if type_ == "tool_call"]


def test_a_publish_that_would_be_refused_raises_no_card(world):  # noqa: F811
    world.seed()
    save(world, bad_spec("hot"))
    run_id = world.architect_run("architect.publish_agent", {"id": "hot"})
    done = world.finish(run_id)  # nobody decides anything

    (call_id,) = call_ids(world, run_id)
    result = result_of(world, run_id, call_id)
    assert result["status"] == "error"
    error = json.loads(result["content"])["error"]
    assert error["code"] == "would_be_refused"
    assert "does not accept a temperature setting" in error["message"]
    assert "model_settings.temperature" in error["message"]
    assert "would_be_refused" in done["output"]  # the model read it

    types = [t for _s, _k, t, _d in event_rows(world.worker.engine, uuid.UUID(run_id))]
    assert "tool_approval_waiting" not in types
    store = ApprovalStore(world.worker.engine)
    assert store.list(world.tenant, "pending")[0] == [] and store.list(world.tenant, "decided")[0] == []
    assert world.agent_versions("hot") == []


def test_only_the_calls_that_can_succeed_raise_cards(world):  # noqa: F811
    world.seed()
    save(world, bad_spec("hot"))
    save(world, agent_spec(id="fine"))
    run_id = str(uuid.uuid4())
    calls = [{"tool": "architect.publish_agent", "args": {"id": slug}} for slug in ("hot", "fine")]
    world.post(f"/agents/{world.architect_id}/runs", {
        "run_id": run_id, "input": json.dumps({"calls": calls}), "model": {"provider": "test", "name": "approval"},
    })
    (waiting,) = wait_waiting(world.worker, uuid.UUID(run_id))
    assert waiting["args"] == {"id": "fine"} and "refusal" not in waiting
    assert waiting["batch"] == [waiting["tool_call_id"]]  # an AG-UI interrupt waits for every member of the batch
    world.decide(run_id, True)
    done = world.finish(run_id)
    refused, published = call_ids(world, run_id)
    assert result_of(world, run_id, refused)["status"] == "error"
    assert result_of(world, run_id, published)["status"] == "ok"
    assert "would_be_refused" in done["output"]
    assert world.agent_versions("hot") == [] and len(world.agent_versions("fine")) == 1


def test_a_card_that_is_raised_anyway_carries_the_refusal(world):  # noqa: F811
    """A run recorded before the preflight step still raises its card (replay), and so does one whose draft changed
    between the preflight and the card: the waiting event then says so in a field, not only in prose."""
    from eap_worker.capabilities import _card_facts

    save(world, bad_spec("hot"))
    facts = _card_facts(world.tenant, {"tool_name": "architect__publish_agent", "args": {"id": "hot"}})
    assert "It would be refused now" in facts["summary"]
    assert facts["refusal"]["code"] == "publish_refused" and facts["refusal"]["fix"]
    save(world, agent_spec(id="fine"))
    fine = _card_facts(world.tenant, {"tool_name": "architect__publish_agent", "args": {"id": "fine"}})
    assert "refusal" not in fine
