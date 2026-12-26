"""The Architect's publish runs in the worker, with no caller to check: a workflow with a `kb.originals.move` step is
published only for the knowledge bases its approval records. Postgres."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from eap_run_store import definitions
from eap_worker.card_binding import approved_originals
from worker_tests.kb_ingest_helpers import create_kb
from worker_tests.test_kb_originals import kb_tenant, store  # noqa: F401 - fixtures


def draft(engine, tenant, kb_id) -> str:
    spec = {"name": "Move", "input_schema": {"type": "object"}, "start": "move", "steps": [
        {"id": "move", "type": "tool", "tool_id": "kb.originals.move", "input": {"knowledge_base_id": kb_id}}]}
    workflow_id = str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO workflows (id, tenant_id, name, draft_spec, created_at, updated_at)"
                 " VALUES (:i, :t, 'Move', CAST(:s AS jsonb), now(), now())"),
            {"i": workflow_id, "t": tenant, "s": json.dumps(spec)})
    return workflow_id


@pytest.fixture
def workflows_of(worker, kb_tenant):
    yield
    with worker.engine.begin() as conn:
        for table in ("workflow_versions", "workflows"):
            conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": kb_tenant})


def test_publishing_without_a_checked_approval_is_refused(worker, store, kb_tenant, workflows_of):
    kb_id = create_kb(store, kb_tenant)
    workflow_id = draft(worker.engine, kb_tenant, kb_id)
    with pytest.raises(definitions.DefinitionInvalid) as refused, worker.engine.begin() as conn:
        definitions.publish_workflow(conn, kb_tenant, workflow_id, created_by="architect")
    assert refused.value.code == "kb_originals_not_allowed" and kb_id in refused.value.detail
    with worker.engine.begin() as conn:
        done = definitions.publish_workflow(
            conn, kb_tenant, workflow_id, created_by="architect", originals_allowed=[kb_id])
    assert done.version["version"] == 1


@pytest.mark.parametrize("data,expected", [
    ({"kb_originals": ["a", "b"]}, {"a", "b"}), ({"decided_by": "someone"}, set()), (None, set()),
])
def test_the_approval_names_what_was_checked(data, expected):
    event = None if data is None else SimpleNamespace(data=data)
    log = SimpleNamespace(get_event=lambda tenant, run, key: event if key == "tool:c1:approval:decision" else None)
    assert approved_originals(log, "t", "r", "c1") == expected
