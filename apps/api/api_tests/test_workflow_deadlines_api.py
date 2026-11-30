"""Deadlines and timeout handling over the API: publish validation, the example and the guide that quotes it, and
what the approvals inbox says about a wait."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from eap_api.app import create_app
from eap_schemas.workflows import WorkflowSpec

from .conftest import get_auth_header
from .run_helpers import PG_URL, cleanup_tenant, requires_pg
from .test_run_e2e import REPO_ROOT
from .test_workflow_loops_examples import SNIPPET, resolve_pointer

EXAMPLE = REPO_ROOT / "examples" / "workflows" / "approval-escalation.json"
GUIDE = REPO_ROOT / "docs" / "workflows" / "deadlines.md"
BASE = "/api/v1/workflows"


def example() -> dict[str, Any]:
    return json.loads(EXAMPLE.read_text())


def test_the_example_validates():
    WorkflowSpec.model_validate(example()["spec"])


def test_every_snippet_of_the_guide_equals_the_example_it_quotes():
    snippets = list(SNIPPET.finditer(GUIDE.read_text()))
    assert snippets
    for match in snippets:
        assert match["file"] == EXAMPLE.name
        assert json.loads(match["body"]) == resolve_pointer(example(), match["pointer"])


@pytest.fixture
def world():
    tenant = f"deadline_{uuid.uuid4().hex[:8]}"
    app = create_app(database_url=PG_URL)
    with TestClient(app) as client:
        yield tenant, client, get_auth_header(tenant, "alice"), app
    engine = create_engine(PG_URL)
    try:
        cleanup_tenant(engine, tenant)
    finally:
        engine.dispose()


@requires_pg
def test_the_example_publishes_without_warnings(world):
    _, client, headers, _app = world
    created = client.post(BASE, json={"spec": example()["spec"]}, headers=headers)
    assert created.status_code == 201, created.text
    published = client.post(f"{BASE}/{created.json()['id']}/versions", headers=headers)
    assert published.status_code == 201, published.text
    assert published.json().get("warnings") in (None, [])


@requires_pg
@pytest.mark.parametrize(("step", "message"), [
    ({}, "exactly one of 'timeout_hours', 'timeout' and 'deadline'"),
    ({"timeout": "P91D"}, "at most 90 days"),
    ({"deadline": "2026-12-01T09:00:00"}, "offset"),
    ({"timeout": "P1D", "on_timeout": "continue"}, "timeout_next"),
    ({"timeout": "P1D", "on_timeout": "default"}, "on_timeout"),
])
def test_an_invalid_wait_is_a_422_that_names_the_step(world, step, message):
    _, client, headers, _app = world
    spec = {"name": "Gate", "input_schema": {"type": "object"}, "start": "gate",
            "steps": [{"id": "gate", "type": "approval", "prompt": "ok?", **step}]}
    refused = client.post(BASE, json={"spec": spec}, headers=headers)
    assert refused.status_code == 422, refused.text
    assert "gate" in refused.text and message in refused.text


@requires_pg
def test_the_inbox_says_when_a_wait_ends_what_happens_then_and_whether_it_reminded(world):
    tenant, client, headers, app = world
    run_store, event_log = app.state.run_stores
    run_id = uuid.uuid4()
    run_store.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", run_id)
    assert run_store.mark_running(tenant, run_id)
    deadline = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    event_log.append_approval_waiting(tenant, run_id, "step", "gate", {
        "step_id": "gate", "prompt": "ok?", "workflow_id": str(run_id), "deadline": deadline,
        "on_timeout": "continue", "timeout_next": "late", "deadline_reason": "run",
    })
    [item] = client.get("/api/v1/approvals", headers=headers).json()["items"]
    assert (item["on_timeout"], item["timeout_next"], item["deadline_reason"], item["reminded_at"]) == (
        "continue", "late", "run", None)
    assert event_log.append_step_reminder(tenant, run_id, "gate", {"step_id": "gate", "deadline": deadline})
    one = client.get(f"/api/v1/approvals/{run_id}/step/gate", headers=headers).json()
    assert datetime.fromisoformat(one["reminded_at"]) <= datetime.now(timezone.utc)
    assert one["deadline"] == deadline
