"""Where the platform enqueues (DB-free): a closed list, each site naming a partition key.

DBOS accepts an enqueue on a partitioned queue without a partition key and then never dequeues it, so a
new enqueue site has to be added here and given a test of its key."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from eap_schemas.run_queue import LEGACY_RUN_QUEUE_NAME, RUN_QUEUE_NAME

ROOT = Path(__file__).resolve().parents[3]
ENQUEUE = re.compile(r"\.enqueue\(|\benqueue_workflow(?:_async)?\(|[Qq]ueue\w*\.enqueue(?:_async)?\(")
SITES = {
    "apps/api/src/eap_api/launcher.py",  # api_tests/test_run_queue_launcher.py
    "apps/worker/src/eap_worker/architect_evals.py",  # below
    "apps/worker/src/eap_worker/kb_source_sync.py",  # kb_ingest queue, test_kb_ingest_queue.py
    "apps/worker/src/eap_worker/kb_source_tools.py",  # below
    "apps/worker/src/eap_worker/observational.py",  # memory queue, partitioned by conversation
    "apps/worker/src/eap_worker/run_handoff.py",  # run and kb_ingest queues, test_handoff_relaunch.py
    "apps/worker/src/eap_worker/run_queue.py",  # test_run_queue.py (schedules, external sweep)
}


def _sources():
    for pattern in ("apps/*/src", "packages/*/src", "plugins/*/src"):
        for src in ROOT.glob(pattern):
            yield from src.rglob("*.py")


def test_every_enqueue_site_is_known():
    found = {str(p.relative_to(ROOT)) for p in _sources() if ENQUEUE.search(p.read_text())}
    assert found == SITES


def test_only_the_contract_module_spells_the_run_queue_names():
    quoted = {f'"{RUN_QUEUE_NAME}"', f'"{LEGACY_RUN_QUEUE_NAME}"'}
    found = {str(p.relative_to(ROOT)) for p in _sources() if any(q in p.read_text() for q in quoted)}
    assert found == {"packages/shared-schemas/src/eap_schemas/run_queue.py"}


class _Client:
    def __init__(self) -> None:
        self.options: list[dict] = []

    def enqueue(self, options, *args) -> None:
        self.options.append(options)


@pytest.fixture
def dbos_client(monkeypatch):
    from eap_worker import kb_source_sync, runtime

    client = _Client()
    monkeypatch.setattr(kb_source_sync, "_dbos_client", lambda: client)
    fake = SimpleNamespace(settings=SimpleNamespace(app_version="m1"))
    monkeypatch.setattr(runtime, "get_runtime", lambda: fake)
    return client


def test_the_sync_tool_enqueues_in_the_tenant_partition(dbos_client):
    from eap_worker import kb_source_tools

    kb_source_tools._launch_kb_source_sync(
        run_id=uuid.uuid4(), tenant_id="t_acme", source_id="s", request_json="{}"
    )
    (options,) = dbos_client.options
    assert (options["queue_name"], options["queue_partition_key"]) == (RUN_QUEUE_NAME, "t_acme")


def test_the_architect_eval_tool_enqueues_in_the_tenant_partition(dbos_client):
    from eap_worker import architect_evals

    architect_evals._enqueue(uuid.uuid4(), "t_acme", "{}", None)
    (options,) = dbos_client.options
    assert (options["queue_name"], options["queue_partition_key"]) == (RUN_QUEUE_NAME, "t_acme")
