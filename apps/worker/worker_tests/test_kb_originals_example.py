"""The documented example `examples/workflows/kb-originals-move.json` (docs/knowledge/originals.md): published and
run on the real worker with a fake catalogue source and an fs blob store."""

from __future__ import annotations

import json
import re
from pathlib import Path

from sqlalchemy import text

from worker_tests import workflow_run_helpers as runs
from worker_tests.conftest import APP_VERSION, wait_terminal
from worker_tests.test_kb_originals import blobs  # noqa: F401 - fixtures
from worker_tests.test_kb_source_sync import env, fake, launched  # noqa: F401 - fixtures

REPO = Path(__file__).resolve().parents[3]
EXAMPLE = REPO / "examples" / "workflows" / "kb-originals-move.json"
GUIDE = REPO / "docs" / "knowledge" / "originals.md"
PLACEHOLDER = "00000000-0000-0000-0000-000000000000"


def example() -> dict:
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def test_the_guide_quotes_the_example_and_links_it():
    guide = GUIDE.read_text(encoding="utf-8")
    quoted = re.search(r"<!-- example: kb-originals-move.json /spec/steps/2 -->\n```json\n(.*?)\n```", guide, re.DOTALL)
    assert quoted and json.loads(quoted[1]) == example()["spec"]["steps"][2]
    assert "(../../examples/workflows/kb-originals-move.json)" in guide


def test_the_example_counts_documents_still_being_ingested_as_busy_and_moves_them_next_time(
    client, worker, env, blobs, launched,
):
    spec = json.loads(json.dumps(example()["spec"]).replace(PLACEHOLDER, env.kb_id))
    workflow_id, version_id = runs.publish_workflow(env.engine, env.tenant, spec)

    def run() -> dict:
        run_id = runs.enqueue_workflow_run(
            client, worker.run_store, tenant_id=env.tenant, workflow_id=workflow_id, version_id=version_id,
            input_value={"source_id": env.source.id}, app_version=APP_VERSION)
        done = wait_terminal(worker.run_store, env.tenant, run_id, timeout=120)
        assert done["status"] == "completed", done["error"]
        return json.loads(done["output"]) if isinstance(done["output"], str) else done["output"]

    try:
        first = run()  # the ingests of this sync have not finished: nothing to move yet
        documents = first["counts"]["busy"]
        assert documents > 0 and first["counts"]["moved"] == 0
        with env.engine.begin() as conn:
            conn.execute(text("UPDATE kb_documents SET status = 'ready', active_version = latest_version"
                              " WHERE tenant_id = :t"), {"t": env.tenant})
        second = run()
        assert second["counts"]["moved"] == documents and second["counts"]["busy"] == 0
        assert second["counts"]["remaining"] == 0
    finally:
        runs.cleanup_definitions(env.engine, env.tenant)
