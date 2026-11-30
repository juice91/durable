"""Supervision settings of an agent (the Bot model) and the definition of a change that widens what runs can use."""

from __future__ import annotations

import hashlib
import json

import pytest
from pydantic import ValidationError

from eap_schemas import AgentSpec, canonical_spec_hash
from eap_schemas.supervision import (
    WORKFLOW_MANAGEMENT_TOOL_ID,
    WORKFLOW_MANAGEMENT_TOOL_NAMES,
    SupervisionSpec,
    effective_supervision,
    widening_reasons,
)

BASE = {"name": "Bot", "instructions": "Watch.", "model": {"provider": "test", "name": "echo"}}


def spec(**extra):
    return AgentSpec.model_validate({**BASE, **extra})


# ------------------------------------------------------------------------------------- the section


def test_a_spec_without_supervision_keeps_its_json_and_hash():
    dumped = spec().model_dump(mode="json")
    assert "supervision" not in dumped
    expected = hashlib.sha256(json.dumps(dumped, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert canonical_spec_hash(spec()) == expected


@pytest.mark.parametrize("value", [
    None,
    {},
    {"change_approval": "every_change", "notify_on": ["attention", "failure", "approval_needed"], "digest": None,
     "on_failure": {"mode": "notify_only"}},
    {"notify_on": ["approval_needed", "failure", "attention"]},
])
def test_an_empty_or_all_default_section_is_omitted(value):
    parsed = spec(supervision=value)
    assert parsed.supervision is None
    assert "supervision" not in parsed.model_dump(mode="json")
    assert canonical_spec_hash(parsed) == canonical_spec_hash(spec())


def test_the_defaults():
    defaults = effective_supervision(spec())
    assert defaults.change_approval == "every_change"
    assert defaults.notify_on == ("attention", "failure", "approval_needed")
    assert defaults.digest is None
    assert defaults.on_failure.mode == "notify_only"
    assert defaults.on_failure.failures is None


def test_a_set_section_round_trips_and_changes_the_hash():
    parsed = spec(supervision={
        "change_approval": "first_publish", "notify_on": ["failure"], "digest": {"time": "08:30", "timezone": "Asia/Taipei"},
        "on_failure": {"mode": "pause_after", "failures": 3},
    })
    dumped = parsed.model_dump(mode="json")["supervision"]
    assert dumped == {
        "change_approval": "first_publish", "notify_on": ["failure"],
        "digest": {"time": "08:30", "timezone": "Asia/Taipei"}, "on_failure": {"mode": "pause_after", "failures": 3},
    }
    assert AgentSpec.model_validate(parsed.model_dump(mode="json")) == parsed
    assert canonical_spec_hash(parsed) != canonical_spec_hash(spec())


def test_equal_settings_written_in_another_order_hash_the_same():
    a = spec(supervision={"notify_on": ["failure", "attention"]})
    b = spec(supervision={"notify_on": ["attention", "failure"]})
    assert canonical_spec_hash(a) == canonical_spec_hash(b)


def test_an_empty_notify_list_is_a_setting_of_its_own():
    parsed = spec(supervision={"notify_on": []})
    assert parsed.supervision is not None and parsed.supervision.notify_on == ()


@pytest.mark.parametrize("value", [
    {"change_approval": "never"},
    {"notify_on": ["success"]},
    {"notify_on": ["failure", "failure"]},
    {"digest": {"time": "24:00", "timezone": "UTC"}},
    {"digest": {"time": "8:30", "timezone": "UTC"}},
    {"digest": {"time": "08:30", "timezone": "Mars/Olympus"}},
    {"digest": {"time": "08:30"}},
    {"on_failure": {"mode": "pause_after"}},
    {"on_failure": {"mode": "pause_after", "failures": 0}},
    {"on_failure": {"mode": "pause_after", "failures": 21}},
    {"on_failure": {"mode": "notify_only", "failures": 2}},
    {"on_failure": {"mode": "retry"}},
    {"extra": 1},
])
def test_invalid_settings_are_refused(value):
    with pytest.raises(ValidationError):
        spec(supervision=value)


# ------------------------------------------------------------------------------- the capability


def test_the_capability_reserves_its_tool_names():
    assert WORKFLOW_MANAGEMENT_TOOL_ID == "workflows.manage"
    assert "workflows__publish" in WORKFLOW_MANAGEMENT_TOOL_NAMES
    spec(tools=[WORKFLOW_MANAGEMENT_TOOL_ID])
    with pytest.raises(ValidationError, match="workflow management"):
        spec(tools=[WORKFLOW_MANAGEMENT_TOOL_ID],
             agent_tools=[{"agent_id": "11111111-1111-1111-1111-111111111111", "name": "workflows__publish"}])
    with pytest.raises(ValidationError, match="workflow management"):
        spec(tools=[WORKFLOW_MANAGEMENT_TOOL_ID],
             workflow_tools=[{"workflow_id": "11111111-1111-1111-1111-111111111111", "name": "workflows__publish"}])
    spec(agent_tools=[{"agent_id": "11111111-1111-1111-1111-111111111111", "name": "workflows__publish"}])


def test_the_architect_cannot_grant_the_capability():
    from eap_schemas.architect import is_denied_tool

    assert is_denied_tool(WORKFLOW_MANAGEMENT_TOOL_ID)
    assert not is_denied_tool("workflow.return")


# ---------------------------------------------------------------------------------- "widens"


def http(step_id, url, headers=None, **extra):
    return {"id": step_id, "type": "tool", "tool_id": "http.request",
            "input": {"method": "GET", "url": url, **({"headers": headers} if headers else {}), **extra}}


def wf(*steps):
    return {"name": "w", "steps": list(steps)}


AGENT = {"id": "write", "type": "agent", "agent_id": "11111111-1111-1111-1111-111111111111"}
BASE_WF = wf(http("fetch", "https://api.example.com/a", {"Authorization": "secret:alpha"}), AGENT)


def test_the_same_or_a_smaller_footprint_does_not_widen():
    assert widening_reasons([BASE_WF], [BASE_WF]) == []
    assert widening_reasons([BASE_WF], [wf(AGENT)]) == []
    changed_path = wf(http("fetch", "https://api.example.com/b?x=1", {"Authorization": "secret:alpha"}), AGENT)
    assert widening_reasons([BASE_WF], [changed_path]) == []


@pytest.mark.parametrize("extra,expected", [
    (http("two", "https://api.example.com/c", {"X-Key": "secret:beta"}), "uses a new secret: beta"),
    (http("two", "https://other.example.net/c"), "reaches a new host: other.example.net"),
    ({"id": "two", "type": "tool", "tool_id": "tickets.create", "input": {"title": "t", "body": "b"}},
     "uses a new tool: tickets.create"),
    ({"id": "two", "type": "agent", "agent_id": "22222222-2222-2222-2222-222222222222"},
     "runs a new agent: 22222222-2222-2222-2222-222222222222"),
    ({"id": "two", "type": "agent", "agent_id": "11111111-1111-1111-1111-111111111111", "version": 2},
     "runs a new agent: 11111111-1111-1111-1111-111111111111 version 2"),
    ({"id": "two", "type": "workflow", "workflow_id": "33333333-3333-3333-3333-333333333333", "input": {}},
     "runs a new workflow: 33333333-3333-3333-3333-333333333333"),
    (http("two", "https://img.example.com/x", body_from_url={
        "url": "https://cdn.example.org/y.png", "allowed_hosts": ["cdn.example.org"]}), "reaches a new host: cdn.example.org"),
    (http("two", {"$ref": "input.url"}), "computes a new value at run time"),
])
def test_anything_new_widens(extra, expected):
    reasons = widening_reasons([BASE_WF], [wf(*BASE_WF["steps"], extra)])
    assert any(r.startswith(expected) for r in reasons), reasons


def test_sending_a_known_secret_to_another_known_host_widens():
    old = wf(*BASE_WF["steps"], http("other", "https://other.example.net/c"))
    new = wf(http("fetch", "https://api.example.com/a", {"Authorization": "secret:alpha"}), AGENT,
             http("other", "https://other.example.net/c", {"Authorization": "secret:alpha"}))
    assert widening_reasons([old], [new]) == ["sends secret alpha to a new host: other.example.net"]


def test_a_changed_run_time_url_widens_even_at_the_same_path():
    old = wf(http("fetch", {"$template": "https://api.example.com/{{ steps.a.output }}"}))
    new = wf(http("fetch", {"$ref": "input.url"}))
    assert any(r.startswith("computes a new value at run time") for r in widening_reasons([old], [new]))
    assert widening_reasons([old], [old]) == []


@pytest.mark.parametrize("field", ["headers", "query"])
def test_headers_or_a_query_computed_at_run_time_widen(field):
    # A computed string equal to `secret:<name>` is resolved when the request is sent.
    old = wf(http("fetch", "https://api.example.com/a"))
    for value in ({"$ref": "input.h"}, {"X-Key": {"$ref": "steps.pick.output.key"}}):
        new = wf({"id": "fetch", "type": "tool", "tool_id": "http.request",
                  "input": {"method": "GET", "url": "https://api.example.com/a", field: value}})
        reasons = widening_reasons([old], [new])
        assert len(reasons) == 1 and reasons[0].startswith(f"computes a new value at run time: {field}"), reasons
        assert widening_reasons([new], [new]) == []


def test_child_workflows_count():
    child = wf(http("post", "https://child.example.com/x", {"X": "secret:child"}))
    reasons = widening_reasons([BASE_WF], [BASE_WF, child])
    assert "uses a new secret: child" in reasons and "reaches a new host: child.example.com" in reasons


@pytest.mark.parametrize("new", [
    wf(AGENT),  # the gate removed
    wf({"id": "skip", "type": "branch", "cases": [], "default": "write"}, {"id": "gate", "type": "approval"}, AGENT),
])
def test_changing_a_workflow_that_waits_for_a_person_needs_approval(new):
    old = wf({"id": "gate", "type": "approval", "prompt": "ok?"}, AGENT)
    assert widening_reasons([old], [new]) == ["changes a workflow that has a step waiting for a person"]
    assert widening_reasons([old], [old]) == []


def test_workflow_return_uses_nothing():
    done = {"id": "done", "type": "tool", "tool_id": "workflow.return", "input": {"value": 1}}
    assert widening_reasons([BASE_WF], [wf(*BASE_WF["steps"], done)]) == []


def test_with_nothing_published_everything_is_new():
    assert "uses a new secret: alpha" in widening_reasons([], [BASE_WF])


def test_spec_is_frozen_model():
    assert SupervisionSpec().model_config["frozen"] is True
