"""Run options beyond running a published version need `edit` on the target on every entry point: the native run, turn,
conversation and eval run routes follow the rule of AG-UI (test_agui_signed_in_users.py), and a personal API key follows
its owner's rule for `resourceId`."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text

from eap_api.launcher import DBOSRunLauncher, LauncherSettings, get_run_launcher

from .conftest import get_auth_header
from .iam_model_engine import AllowAll
from .run_helpers import requires_pg
from .test_agui6_agent_endpoints import ag, agui_settings, body, post, runs_of, tenant, user, worker  # noqa: F401
from .test_agui_signed_in_users import ME, OTHER_MODEL, NoEdit, signed_in  # noqa: F401 - fixture

pytestmark = requires_pg
API = "/api/v1"
OPTIONS = [
    ({"version": "draft"}, "draft_not_allowed"),
    ({"model": OTHER_MODEL}, "model_override_not_allowed"),
    ({"model_settings": {"temperature": 0.5}}, "model_settings_override_not_allowed"),
]


def start_run(w, options: dict[str, Any], headers=None):
    payload = {"run_id": str(uuid.uuid4()), "input": "hello", **options}
    return w.client.post(f"{API}/agents/{w.agent}/runs", json=payload, headers=headers or w.me)


def conversation(w, payload: dict[str, Any], headers=None):
    return w.client.post(f"{API}/agents/{w.agent}/conversations", json=payload, headers=headers or w.me)


def start_turn(w, conversation_id: str, options: dict[str, Any], headers=None):
    payload = {"run_id": str(uuid.uuid4()), "input": "hello", **options}
    return w.client.post(f"{API}/conversations/{conversation_id}/runs", json=payload, headers=headers or w.me)


def count(w, table: str) -> int:
    queries = {
        "runs": "SELECT count(*) FROM runs WHERE tenant_id = :t",
        "conversations": "SELECT count(*) FROM conversations WHERE tenant_id = :t",
    }
    with w.app.state.database_engine.connect() as conn:
        return conn.execute(text(queries[table]), {"t": w.tenant}).scalar_one()


def refused(response, code: str) -> None:
    assert response.status_code == 403, response.text
    assert response.json()["detail"][0]["type"] == code


@pytest.mark.parametrize(("options", "code"), OPTIONS)
def test_a_run_and_a_turn_need_edit_for_the_option(signed_in, options, code):
    signed_in.use(NoEdit())
    created = conversation(signed_in, {})
    assert created.status_code == 201, created.text
    refused(start_run(signed_in, options), code)
    refused(start_turn(signed_in, created.json()["id"], options), code)
    assert count(signed_in, "runs") == 0


@pytest.mark.parametrize("options", [options for options, _ in OPTIONS])
def test_with_edit_a_run_and_a_turn_take_the_option(signed_in, options):
    signed_in.use(AllowAll())
    created = conversation(signed_in, {}).json()
    for response in (start_run(signed_in, options), start_turn(signed_in, created["id"], options)):
        assert response.status_code in (201, 202), response.text


def test_without_edit_a_published_version_still_runs(signed_in):
    signed_in.use(NoEdit())
    created = conversation(signed_in, {}).json()
    for options in ({}, {"version": 1}, {"model_settings": {}}):
        response = start_run(signed_in, options)
        assert response.status_code in (201, 202), response.text
    assert start_turn(signed_in, created["id"], {}).status_code in (201, 202)


def test_a_new_conversation_with_another_resource_needs_edit(signed_in):
    signed_in.use(NoEdit())
    refused(conversation(signed_in, {"resource_id": "zitadel:someone-else"}), "resource_not_allowed")
    assert count(signed_in, "conversations") == 0
    for payload in ({}, {"resource_id": ME}):
        response = conversation(signed_in, payload)
        assert response.status_code == 201 and response.json()["resource_id"] == ME, response.text
    signed_in.use(AllowAll())
    assert conversation(signed_in, {"resource_id": "end-user-7"}).json()["resource_id"] == "end-user-7"


def test_a_draft_eval_run_needs_edit(signed_in):
    # The scripted worker of `ag` plays agent turns only: this one just accepts the eval run's hand-off.
    signed_in.app.dependency_overrides[get_run_launcher] = lambda: DBOSRunLauncher(
        LauncherSettings("postgresql://unused/x", "dbos", "authoring-test"), client=SimpleNamespace(enqueue=lambda *a: None)
    )
    signed_in.use(AllowAll())
    suite = signed_in.client.post(
        f"{API}/agents/{signed_in.agent}/eval-suites",
        json={"name": "smoke", "evaluators": [{"kind": "equals_expected"}]}, headers=signed_in.me,
    )
    assert suite.status_code == 201, suite.text
    case = signed_in.client.post(
        f"{API}/eval-suites/{suite.json()['id']}/cases", json={"name": "c", "input": "hi"}, headers=signed_in.me
    )
    assert case.status_code == 201, case.text

    def start(version):
        payload = {"run_id": str(uuid.uuid4()), "suite_id": suite.json()["id"], "version": version}
        return signed_in.client.post(f"{API}/agents/{signed_in.agent}/evals/runs", json=payload, headers=signed_in.me)

    signed_in.use(NoEdit())
    refused(start("draft"), "draft_not_allowed")
    assert count(signed_in, "runs") == 0
    assert start(1).status_code in (201, 202)
    signed_in.use(AllowAll())
    assert start("draft").status_code in (201, 202)


def test_the_loopback_dev_bearer_is_unchanged(signed_in):
    from fastapi.testclient import TestClient

    signed_in.use(NoEdit())
    with TestClient(signed_in.app, client=("127.0.0.1", 40000)) as local:
        signed_in.client = local
        assert start_run(signed_in, {"version": "draft"}, signed_in.dev).status_code in (201, 202)
        made = conversation(signed_in, {"resource_id": "end-user-7"}, signed_in.dev)
        assert made.status_code == 201, made.text
        assert start_turn(signed_in, made.json()["id"], {"model": OTHER_MODEL}, signed_in.dev).status_code in (201, 202)


# --------------------------------------------------------------------------- API keys on AG-UI


def key_headers(w, route: str) -> tuple[dict[str, str], str]:
    made = w.client.post(f"{API}/{route}", json={"name": uuid.uuid4().hex[:8], "scopes": ["agui:run"]}, headers=w.me)
    assert made.status_code == 201, made.text
    return {"Authorization": f"Bearer {made.json()['key']}"}, made.json()["id"]


def agui(w, headers, options: dict[str, Any], thread: str):
    return post(w.client, w.agent, body(thread, "r1", user("u1", "hello"), forwardedProps={"pydanticos": options}), headers)


def test_a_personal_key_follows_its_owners_resource_rule(signed_in):
    signed_in.use(AllowAll())
    headers, key_id = key_headers(signed_in, "iam/me/api-keys")
    signed_in.use(NoEdit())
    status, error, _ = agui(signed_in, headers, {"resourceId": "zitadel:someone-else"}, "t1")
    assert status == 403 and error["detail"][0]["type"] == "resource_not_allowed", error
    assert runs_of(signed_in.app, signed_in.tenant) == []
    for thread, options in (("t2", {}), ("t3", {"resourceId": ME}), ("t4", {"resourceId": f"apikey:{key_id}"})):
        assert agui(signed_in, headers, options, thread)[0] == 200, options
    signed_in.use(AllowAll())
    assert agui(signed_in, headers, {"resourceId": "end-user-7"}, "t5")[0] == 200
    # Like every key, it may not run the draft or override the model, whatever its owner may.
    status, error, _ = agui(signed_in, headers, {"version": "draft"}, "t6")
    assert status == 403 and error["detail"][0]["type"] == "draft_not_allowed", error


def test_a_tenant_key_names_its_end_users_resources(signed_in):
    signed_in.use(AllowAll())
    headers, _ = key_headers(signed_in, "api-keys")
    signed_in.use(NoEdit())
    assert agui(signed_in, headers, {"resourceId": "end-user-7"}, "t1")[0] == 200


# --------------------------------------------------------------------------- AG-UI workflows


@pytest.mark.parametrize("caller", ["me", "dev"])
def test_a_workflow_run_refuses_model_settings(signed_in, caller):
    from fastapi.testclient import TestClient

    signed_in.use(AllowAll())
    options = {"input": {"q": "x"}, "modelSettings": {"temperature": 0.5}}
    payload = body("w1", "r1", forwardedProps={"pydanticos": options})
    with TestClient(signed_in.app, client=("127.0.0.1", 40000)) as local:
        r = local.post(
            f"{API}/ag-ui/workflows/{signed_in.workflow}", json=payload, headers=getattr(signed_in, caller)
        )
    assert r.status_code == 422, r.text
    item = r.json()["detail"][0]
    assert item["type"] == "run_option_unsupported" and item["loc"][-1] == "modelSettings"
    assert count(signed_in, "runs") == 0
