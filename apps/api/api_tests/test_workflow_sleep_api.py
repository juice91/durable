"""The `sleep` step over the API: publish validation, the example and the guide that quotes it, and the run view."""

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
from eap_run_store import EventLog, RunStore

from .conftest import get_auth_header
from .run_helpers import PG_URL, cleanup_tenant, requires_pg
from .test_run_e2e import REPO_ROOT
from .test_workflow_loops_examples import SNIPPET, resolve_pointer

EXAMPLE = REPO_ROOT / "examples" / "workflows" / "scheduled-follow-up.json"
GUIDE = REPO_ROOT / "docs" / "workflows" / "sleep.md"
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
    tenant = f"sleep_{uuid.uuid4().hex[:8]}"
    app = create_app(database_url=PG_URL)
    with TestClient(app) as client:
        yield tenant, client, get_auth_header(tenant, "alice")
    engine = create_engine(PG_URL)
    try:
        cleanup_tenant(engine, tenant)
    finally:
        engine.dispose()


def _spec(step: dict[str, Any]) -> dict[str, Any]:
    return {"name": "Nap", "input_schema": {"type": "object"}, "start": "nap",
            "steps": [{"id": "nap", "type": "sleep", **step}]}


@requires_pg
def test_the_example_publishes_without_warnings(world):
    _, client, headers = world
    created = client.post(BASE, json={"spec": example()["spec"]}, headers=headers)
    assert created.status_code == 201, created.text
    published = client.post(f"{BASE}/{created.json()['id']}/versions", headers=headers)
    assert published.status_code == 201, published.text
    assert published.json().get("warnings") in (None, [])


@requires_pg
@pytest.mark.parametrize(("step", "message"), [
    ({}, "exactly one of 'duration' and 'until'"),
    ({"duration": "P31D"}, "between 1 second and 30 days"),
    ({"duration": "PT3D"}, "ISO 8601"),
    ({"until": "2026-12-01T09:00:00"}, "offset"),
])
def test_an_invalid_sleep_is_a_422_that_names_the_step(world, step, message):
    _, client, headers = world
    refused = client.post(BASE, json={"spec": _spec(step)}, headers=headers)
    assert refused.status_code == 422, refused.text
    assert "nap" in refused.text and message in refused.text


@requires_pg
def test_a_sleeping_run_is_shown_and_listed_with_its_wake_up_time(world):
    tenant, client, headers = world
    engine = create_engine(PG_URL)
    try:
        run_id, wake = uuid.uuid4(), datetime.now(timezone.utc) + timedelta(days=1)
        store = RunStore(engine)
        store.create_workflow_run(tenant, uuid.uuid4(), 1, "{}", run_id)
        store.mark_running(tenant, run_id)
        store.heartbeat(tenant, run_id)
        EventLog(engine).append(tenant, run_id, "step:nap:sleeping", "step_sleeping",
                                {"step_id": "nap", "wake_at": wake.isoformat()})
    finally:
        engine.dispose()
    shown = client.get(f"/api/v1/runs/{run_id}", headers=headers)
    assert shown.status_code == 200, shown.text
    assert shown.json()["display_status"] == "sleeping"
    assert datetime.fromisoformat(shown.json()["wake_at"]) == wake
    listed = client.get("/api/v1/runs?status=sleeping&kind=workflow", headers=headers)
    assert [item["run_id"] for item in listed.json()["items"]] == [str(run_id)], listed.text
