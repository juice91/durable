"""AC.9: workflow publish checks `$ref`s into agent output schemas; GET /workflows/agent-output-schema."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from eap_api.routes.workflows import output_fields, output_ref_problem

from .conftest import get_auth_header
from .run_helpers import requires_pg

BASE = "/api/v1/workflows"

# Closed objects (additionalProperties: false), so an unknown field cannot exist.
TRIAGE = {
    "type": "object",
    "properties": {
        "priority": {"type": "string", "enum": ["high", "low"], "description": "How urgent"},
        "owner": {"type": ["object", "null"], "properties": {"name": {"type": "string"}},
                  "additionalProperties": False},
        "tags": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string"}},
                                            "additionalProperties": False}},
        "extra": {"type": "object"},
    },
    "required": ["priority"],
    "additionalProperties": False,
}
# The same shape with open objects (additionalProperties absent = true, as the runtime validates).
OPEN = {"type": "object", "properties": {"priority": {"type": "string"}, "tags": {"type": "array",
        "items": {"type": "object", "properties": {"label": {"type": "string"}}}}}}


@pytest.mark.parametrize(
    "path,ok",
    [
        ("priority", True),
        ("owner.name", True),
        ("tags.0.label", True),
        ("tags.3", True),
        ("extra.anything.deep", True),  # an object without properties constrains nothing
        ("priorty", False),
        ("priority.x", False),  # into a string
        ("owner.nam", False),
        ("tags.label", False),  # an array needs an index
        ("tags.0.lbl", False),
    ],
)
def test_output_ref_problem_walks_properties_and_items(path, ok):
    problem = output_ref_problem(TRIAGE, path.split("."))
    assert (problem is None) is ok, problem
    assert problem is None or problem.blocking


@pytest.mark.parametrize("path,blocking", [
    ("priorty", False), ("tags.0.lbl", False),  # not listed, but other keys are allowed
    ("priority.x", True), ("tags.label", True),  # cannot exist whatever the agent returns
])
def test_open_objects_follow_additional_properties(path, blocking):
    problem = output_ref_problem(OPEN, path.split("."))
    assert problem is not None and problem.blocking is blocking, problem
    if not blocking:
        assert "the schema allows other fields" in problem.message


def test_additional_properties_true_or_false():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True}
    assert output_ref_problem(schema, ["zzz", "y"]).blocking is False
    closed = output_ref_problem({**schema, "additionalProperties": False}, ["zzz"])
    assert closed.blocking and "'zzz' is not a field of the output (fields: a)" in closed.message


def test_output_fields_lists_readable_paths():
    paths = [f["path"] for f in output_fields(TRIAGE)]
    assert paths == ["priority", "owner", "owner.name", "tags", "tags.0", "tags.0.label", "extra"]
    assert output_fields(TRIAGE)[0] == {"path": "priority", "type": "string", "description": "How urgent"}


# --- through the API -------------------------------------------------------------------------

TENANT_USER = ("tenant-ac9", "alice")


def _auth() -> dict[str, str]:
    return get_auth_header(*TENANT_USER)


def _agent(client, schema: dict[str, Any] | None, *, versions: int = 1) -> str:
    spec: dict[str, Any] = {"name": "Triage", "model": {"provider": "test", "name": "structured"}}
    if schema is not None:
        spec["output"] = {"json_schema": schema}
    resp = client.post("/api/v1/agents", json={"spec": spec}, headers=_auth())
    assert resp.status_code == 201, resp.text
    agent_id = resp.json()["id"]
    assert client.post(f"/api/v1/agents/{agent_id}/versions", headers=_auth()).status_code == 201
    return agent_id


def _workflow(agent_id: str, ref: str, version: int | None) -> dict[str, Any]:
    return {
        "name": "Triage branch",
        "input_schema": {"type": "object"},
        "start": "triage",
        "steps": [
            {"id": "triage", "type": "agent", "agent_id": agent_id, "version": version,
             "input": {"q": {"$ref": "input.q"}}, "next": "route_gate"},
            {"id": "route_gate", "type": "branch",
             "cases": [{"when": {"op": "eq", "left": {"$ref": ref}, "right": "high"}, "next": "done"}],
             "default": "done"},
            {"id": "done", "type": "agent", "agent_id": agent_id, "input": {"q": {"$ref": "steps.triage.output"}}},
        ],
    }


def _publish(client, spec):
    created = client.post(BASE, json={"spec": spec}, headers=_auth())
    assert created.status_code == 201, created.text
    return client.post(f"{BASE}/{created.json()['id']}/versions", headers=_auth())


@requires_pg
def test_pinned_known_field_publishes_without_warnings(client):
    agent_id = _agent(client, TRIAGE)
    resp = _publish(client, _workflow(agent_id, "steps.triage.output.priority", 1))
    assert resp.status_code == 201, resp.text
    assert resp.json()["warnings"] == []


@requires_pg
def test_pinned_unknown_field_is_422(client):
    agent_id = _agent(client, TRIAGE)
    resp = _publish(client, _workflow(agent_id, "steps.triage.output.priorty", 1))
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert "step 'route_gate': $ref 'steps.triage.output.priorty'" in detail
    assert "'priorty' is not a field of the output" in detail


@requires_pg
def test_pinned_unlisted_field_of_an_open_object_only_warns(client):
    agent_id = _agent(client, OPEN)
    resp = _publish(client, _workflow(agent_id, "steps.triage.output.priorty", 1))
    assert resp.status_code == 201, resp.text
    [warning] = resp.json()["warnings"]
    assert warning["code"] == "unlisted_output_field" and warning["path"] == "steps[1]"
    assert "step 'route_gate': $ref 'steps.triage.output.priorty'" in warning["message"]


@requires_pg
def test_unpinned_unknown_field_only_warns(client):
    agent_id = _agent(client, TRIAGE)
    resp = _publish(client, _workflow(agent_id, "steps.triage.output.priorty", None))
    assert resp.status_code == 201, resp.text
    [warning] = resp.json()["warnings"]
    assert warning["code"] == "unpinned_agent_output_ref" and warning["path"] == "steps[1]"
    assert "does not match the latest version's output schema" in warning["message"]


@requires_pg
def test_unpinned_matching_field_still_warns(client):
    agent_id = _agent(client, TRIAGE)
    resp = _publish(client, _workflow(agent_id, "steps.triage.output.priority", None))
    assert resp.status_code == 201, resp.text
    [warning] = resp.json()["warnings"]
    assert warning["code"] == "unpinned_agent_output_ref" and warning["path"] == "steps[1]"
    message = warning["message"]
    assert "step 'route_gate'" in message and "'steps.triage.output.priority'" in message
    assert "matches the latest version's output schema today" in message and "Pin the version" in message


@requires_pg
def test_unpinned_whole_output_ref_does_not_warn(client):
    agent_id = _agent(client, TRIAGE)
    spec = _workflow(agent_id, "steps.triage.output", None)  # `done` also reads the whole output
    resp = _publish(client, spec)
    assert resp.status_code == 201 and resp.json()["warnings"] == []


@requires_pg
def test_field_ref_into_a_text_agent_warns(client):
    agent_id = _agent(client, None)
    resp = _publish(client, _workflow(agent_id, "steps.triage.output.priority", 1))
    assert resp.status_code == 201, resp.text
    assert [w["code"] for w in resp.json()["warnings"]] == ["text_agent_output_ref"]


@requires_pg
def test_agent_output_schema_helper(client):
    agent_id = _agent(client, TRIAGE)
    resp = client.get(f"{BASE}/agent-output-schema", params={"agent_id": agent_id}, headers=_auth())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["version"] == 1 and body["pinned"] is False and body["structured"] is True
    assert body["json_schema"] == TRIAGE and {"priority", "tags.0.label"} <= {f["path"] for f in body["fields"]}

    pinned = client.get(f"{BASE}/agent-output-schema", params={"agent_id": agent_id, "version": 1}, headers=_auth())
    assert pinned.status_code == 200 and pinned.json()["pinned"] is True

    missing = client.get(f"{BASE}/agent-output-schema", params={"agent_id": agent_id, "version": 9}, headers=_auth())
    assert missing.status_code == 404 and missing.json()["detail"] == "Version not found"

    other = client.get(
        f"{BASE}/agent-output-schema", params={"agent_id": agent_id}, headers=get_auth_header("tenant-other", "bob")
    )
    assert other.status_code == 404 and other.json()["detail"] == "Agent not found"

    unknown = client.get(f"{BASE}/agent-output-schema", params={"agent_id": str(uuid.uuid4())}, headers=_auth())
    assert unknown.status_code == 404

    text_id = _agent(client, None)
    text = client.get(f"{BASE}/agent-output-schema", params={"agent_id": text_id}, headers=_auth()).json()
    assert text["structured"] is False and text["json_schema"] is None and text["fields"] == []


@requires_pg
def test_optional_input_ref_warnings(client):
    """A spec with an optional input read by a tool step warns; the same input with a default does not;
    a required input does not."""
    # Create a workflow
    spec = {
        "name": "Optional input test",
        "input_schema": {"type": "object", "properties": {"optional_field": {"type": "string"}}},
        "start": "read",
        "steps": [
            {"id": "read", "type": "tool", "tool_id": "workflow.return",
             "input": {"value": {"$ref": "input.optional_field"}}},
        ],
    }
    resp = client.post(BASE, json={"spec": spec}, headers=_auth())
    assert resp.status_code == 201, resp.text
    wf_id = resp.json()["id"]
    
    # Publish creates version 1
    pub = client.post(f"{BASE}/{wf_id}/versions", headers=_auth())
    assert pub.status_code == 201, pub.text
    # First publish should warn about optional input without default
    warnings = pub.json().get("warnings", [])
    assert any(w["code"] == "optional_input_ref_unguarded" for w in warnings), warnings
    assert "optional_field" in warnings[0]["message"]


@requires_pg
def test_required_input_has_no_warning(client):
    """A required input does not produce a warning."""
    spec = {
        "name": "Required input test",
        "input_schema": {"type": "object", "properties": {"required_field": {"type": "string"}},
                        "required": ["required_field"]},
        "start": "read",
        "steps": [
            {"id": "read", "type": "tool", "tool_id": "workflow.return",
             "input": {"value": {"$ref": "input.required_field"}}},
        ],
    }
    resp = client.post(BASE, json={"spec": spec}, headers=_auth())
    assert resp.status_code == 201, resp.text
    pub = client.post(f"{BASE}/{resp.json()['id']}/versions", headers=_auth())
    assert pub.status_code == 201, pub.text
    # No warnings about required inputs
    assert not any("optional_input_ref" in w["code"] for w in pub.json().get("warnings", []))


@requires_pg
def test_input_guarded_by_an_exists_branch_has_no_warning_but_a_default_does_not_help(client):
    """The designed pattern for an optional input: a branch tests `exists input.x` and leads to the step
    that reads it, so no warning. A schema default alone does not count (the engine applies none)."""
    guarded = {
        "name": "Guarded optional input",
        "input_schema": {"type": "object", "properties": {"part_numbers": {"type": "array", "default": []}}},
        "start": "route_gate",
        "steps": [
            {"id": "route_gate", "type": "branch", "cases": [{"when": {"op": "exists", "left": {"$ref": "input.part_numbers"}}, "next": "targeted"}], "default": "all"},
            {"id": "targeted", "type": "tool", "tool_id": "workflow.return", "input": {"value": {"$ref": "input.part_numbers"}}},
            {"id": "all", "type": "tool", "tool_id": "workflow.return", "input": {"value": "all"}},
        ],
    }
    resp = client.post(BASE, json={"spec": guarded}, headers=_auth())
    assert resp.status_code == 201, resp.text
    pub = client.post(f"{BASE}/{resp.json()['id']}/versions", headers=_auth())
    assert pub.status_code == 201, pub.text
    assert not any("optional_input_ref" in w["code"] for w in pub.json().get("warnings", [])), pub.json()
    unguarded = {
        "name": "Default does not help",
        "input_schema": {"type": "object", "properties": {"default_field": {"type": "string", "default": "yes"}}},
        "start": "read",
        "steps": [{"id": "read", "type": "tool", "tool_id": "workflow.return", "input": {"value": {"$ref": "input.default_field"}}}],
    }
    resp = client.post(BASE, json={"spec": unguarded}, headers=_auth())
    pub = client.post(f"{BASE}/{resp.json()['id']}/versions", headers=_auth())
    assert pub.status_code == 201, pub.text
    messages = [w["message"] for w in pub.json()["warnings"] if w["code"] == "optional_input_ref_unguarded"]
    assert messages and "input.default_field" in messages[0] and "exists" in messages[0]


@requires_pg
def test_step_id_convention_warning_in_the_publish_response(client):
    """A branch not named *_gate and a return not named ret_* publish (201) with one warning each,
    naming the step and the suggested name; a conforming spec publishes without the warning."""
    def spec(gate: str, ret: str) -> dict:
        return {
            "name": "Step naming test", "input_schema": {"type": "object"}, "start": gate,
            "steps": [
                {"id": gate, "type": "branch", "default": ret,
                 "cases": [{"when": {"op": "exists", "left": {"$ref": "input.a"}}, "next": ret}]},
                {"id": ret, "type": "tool", "tool_id": "workflow.return", "input": {"value": {"ok": True}, "outcome": "completed"}},
            ],
        }

    def publish(body: dict) -> list[dict]:
        created = client.post(BASE, json={"spec": body}, headers=_auth())
        assert created.status_code == 201, created.text
        pub = client.post(f"{BASE}/{created.json()['id']}/versions", headers=_auth())
        assert pub.status_code == 201, pub.text
        return [w for w in pub.json().get("warnings", []) if w["code"] == "step_id_convention"]

    bad = publish(spec("gate_check", "r_posted"))
    assert [w["path"] for w in bad] == ["steps[0]", "steps[1]"]
    assert "suggested name 'check_gate'" in bad[0]["message"] and "suggested name 'ret_posted'" in bad[1]["message"]
    assert publish(spec("check_gate", "ret_posted")) == []


@requires_pg
def test_atproto_put_without_read_warning_in_the_publish_response(client):
    """A bare putRecord publishes (201) with the warning; read first and sent with swapRecord it publishes without."""
    pds = "https://pds.example.com/xrpc/com.atproto.repo."
    record = {"$type": "app.bsky.actor.profile", "description": "fake"}
    read = {"id": "read", "type": "tool", "tool_id": "http.request",
            "input": {"method": "GET", "url": pds + "getRecord"}, "next": "put"}

    def publish(*steps: dict) -> list[dict]:
        body = {"name": "Profile edit test", "input_schema": {"type": "object"}, "start": steps[0]["id"], "steps": list(steps)}
        created = client.post(BASE, json={"spec": body}, headers=_auth())
        assert created.status_code == 201, created.text
        pub = client.post(f"{BASE}/{created.json()['id']}/versions", headers=_auth())
        assert pub.status_code == 201, pub.text
        return [w for w in pub.json().get("warnings", []) if w["code"] == "atproto_put_without_read"]

    def put(body: dict) -> dict:
        return {"id": "put", "type": "tool", "tool_id": "http.request",
                "input": {"method": "POST", "url": pds + "putRecord", "json": body}}

    [bare] = publish(put({"record": record}))
    assert bare["path"] == "steps[0]" and "replaces the whole record" in bare["message"]
    assert publish(read, put({"record": record, "swapRecord": {"$ref": "steps.read.output.json.cid"}})) == []
