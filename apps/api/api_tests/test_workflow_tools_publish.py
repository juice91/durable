"""Workflows as tools: the publish-time checks (unknown / foreign / archived / unpublished workflow, missing version,
name conflict) with stable codes, and who may publish (`run` on every referenced workflow)."""

from __future__ import annotations

import uuid

import pytest
from eap_secrets import KEY_ENV, generate_key

from .conftest import get_auth_header
from .run_helpers import requires_pg
from .test_agent_grants_api import _secret, _workflow as _secret_workflow
from .test_agent_grants_api import world as _grants_world  # noqa: F401
from .test_iam_p2b_wave1 import API, WF_SPEC, World
from .test_iam_p2b_wave1 import world as _wave1_world  # noqa: F401

pytestmark = requires_pg


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv(KEY_ENV, generate_key())


def _h(tenant: str) -> dict[str, str]:
    return get_auth_header(tenant, "alice")


def _wf_spec(name: str = "Refund Request") -> dict:
    return {**WF_SPEC, "name": name}


def _workflow(client, headers, spec: dict, publish: bool = True) -> str:
    r = client.post(f"{API}/workflows", json={"spec": spec}, headers=headers)
    assert r.status_code == 201, r.text
    if publish:
        assert client.post(f"{API}/workflows/{r.json()['id']}/versions", headers=headers).status_code == 201
    return r.json()["id"]


def _agent(client, headers, *refs: dict) -> str:
    spec = {"name": f"A{uuid.uuid4().hex[:6]}", "instructions": "i", "model": {"provider": "test", "name": "echo"},
            "workflow_tools": list(refs)}
    r = client.post(f"{API}/agents", json={"spec": spec}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _publish(client, headers, agent_id: str):
    return client.post(f"{API}/agents/{agent_id}/versions", headers=headers)


def test_publishes_and_round_trips_with_defaults_left_out(client, tenant):
    wf = _workflow(client, _h(tenant), _wf_spec())
    r = _publish(client, _h(tenant), _agent(client, _h(tenant), {"workflow_id": wf}))
    assert r.status_code == 201, r.text
    assert r.json()["spec"]["workflow_tools"] == [{"workflow_id": wf}]


@pytest.mark.parametrize("case", ["unknown", "foreign", "unpublished", "version", "archived"])
def test_publish_refusals(client, tenant, case):
    headers = _h(tenant)
    ref: dict
    if case == "unknown":
        ref, code = {"workflow_id": str(uuid.uuid4())}, "workflow_tool_unknown_workflow"
    elif case == "foreign":
        other = f"t{uuid.uuid4().hex[:8]}"
        ref, code = {"workflow_id": _workflow(client, _h(other), _wf_spec())}, "workflow_tool_unknown_workflow"
    elif case == "unpublished":
        ref, code = {"workflow_id": _workflow(client, headers, _wf_spec(), publish=False)}, "workflow_tool_not_published"
    elif case == "version":
        ref = {"workflow_id": _workflow(client, headers, _wf_spec()), "version": 9}
        code = "workflow_tool_version_not_found"
    else:
        wf = _workflow(client, headers, _wf_spec())
        assert client.post(f"{API}/workflows/{wf}/archive", headers=headers).status_code == 200
        ref, code = {"workflow_id": wf}, "workflow_tool_workflow_archived"
    agent_id = _agent(client, headers, ref)
    r = _publish(client, headers, agent_id)
    assert r.status_code == 422, r.text
    assert r.json()["code"] == code, r.text


def test_two_workflows_with_the_same_derived_name_conflict(client, tenant):
    headers = _h(tenant)
    first = _workflow(client, headers, _wf_spec(name="Refund"))
    second = _workflow(client, headers, _wf_spec(name="refund!"))
    r = _publish(client, headers, _agent(client, headers, {"workflow_id": first}, {"workflow_id": second}))
    assert r.status_code == 422 and r.json()["code"] == "workflow_tool_name_conflict", r.text


def test_publish_restore_and_draft_runs_need_run_on_the_workflow(_grants_world: World):  # noqa: F811
    w = _grants_world
    w.use(w.engine)
    wf = _workflow(w.client, w.h("ann"), _wf_spec())
    agent_id = _agent(w.client, w.h("ann"), {"workflow_id": wf})
    assert _publish(w.client, w.h("ann"), agent_id).status_code == 201
    w.engine.roles = {**w.engine.roles, "vic": frozenset()}
    w.grant("vic", "editor", "agent", agent_id)  # may edit, publish and run the agent, nothing on the workflow

    assert _publish(w.client, w.h("vic"), agent_id).status_code == 404  # an unreadable workflow reads as missing
    restore = w.client.post(f"{API}/agents/{agent_id}/versions/1/restore", json={}, headers=w.h("vic"))
    assert restore.status_code == 404, restore.text
    draft = w.client.post(
        f"{API}/agents/{agent_id}/runs", json={"run_id": str(uuid.uuid4()), "input": "x", "version": "draft"},
        headers=w.h("vic"),
    )
    assert draft.status_code == 404, draft.text

    w.grant("vic", "viewer", "workflow", wf)  # readable, still not runnable
    assert _publish(w.client, w.h("vic"), agent_id).status_code == 403
    w.grant("vic", "runner", "workflow", wf)
    spec = w.client.get(f"{API}/agents/{agent_id}", headers=w.h("ann")).json()["draft_spec"]
    changed = {**spec, "instructions": "changed"}  # an unchanged draft cannot be published again (409)
    assert w.client.patch(f"{API}/agents/{agent_id}", json={"spec": changed}, headers=w.h("vic")).status_code == 200
    assert _publish(w.client, w.h("vic"), agent_id).status_code == 201


def test_publishing_grants_the_agent_what_its_workflows_use(_grants_world: World, monkeypatch):  # noqa: F811
    w = _grants_world
    w.use(w.engine)
    _secret(w)
    wf = _secret_workflow(w, user="ann")  # an http.request step naming secret:crm_token
    assert w.client.post(f"{API}/workflows/{wf}/versions", headers=w.h("ann")).status_code == 201
    agent_id = _agent(w.client, w.h("ann"), {"workflow_id": wf})
    card = w.client.get(f"{API}/agents/{agent_id}/publish-grants", headers=w.h("eve")).json()
    assert card["newly_uses"]["secrets"] == ["crm_token"] and card["can_approve"] is False
    assert _publish(w.client, w.h("eve"), agent_id).status_code == 403
    assert _publish(w.client, w.h("ann"), agent_id).status_code == 201
    access = w.client.get(f"{API}/agents/{agent_id}/access", headers=w.h("ann")).json()
    assert [(g["name"], g["used_by_latest"]) for g in access["grants"]] == [("crm_token", True)]
