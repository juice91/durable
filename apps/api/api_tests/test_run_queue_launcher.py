"""Every enqueue of the API's launcher names its queue and a partition key (DB-free)."""

from __future__ import annotations

import uuid

import pytest

from eap_api.launcher import DBOSRunLauncher, LauncherSettings
from eap_schemas.knowledge import kb_ingest_partition_key
from eap_schemas.run_queue import RUN_QUEUE_NAME

TENANT = "t_acme"
RUN = uuid.uuid4()
ON_RUN_QUEUE = {
    "launch": {"agent_id": uuid.uuid4(), "version": 1, "spec_json": "{}", "input_text": "hi"},
    "launch_tool": {"tool_id": "clock.now", "input_json": "{}"},
    "launch_workflow": {"workflow_version_id": "v1", "input_json": "{}"},
    "launch_eval": {"input_json": "{}"},
    "launch_kb_source_sync": {"source_id": "s1", "request_json": "{}"},
    "launch_score": {"scorer_ids": ["s1"]},
}
OWN_QUEUE = {"launch_kb_ingest": {"knowledge_base_id": "kb1", "input_json": "{}"}}


class _Client:
    def __init__(self) -> None:
        self.options: list[dict] = []

    def enqueue(self, options, *args) -> None:
        self.options.append(options)


def _launch(method: str, kwargs: dict, tenant_id: str = TENANT) -> dict:
    client = _Client()
    launcher = DBOSRunLauncher(LauncherSettings("postgresql://unused", "dbos", "m1"), client=client)
    getattr(launcher, method)(run_id=RUN, tenant_id=tenant_id, **kwargs)
    (options,) = client.options
    return options


def test_every_launch_method_is_covered():
    """A new launch method must be listed here, so its partition key is checked."""
    methods = {name for name in vars(DBOSRunLauncher) if name.startswith("launch")}
    assert methods == set(ON_RUN_QUEUE) | set(OWN_QUEUE)


@pytest.mark.parametrize("method", sorted(ON_RUN_QUEUE))
def test_runs_are_enqueued_on_the_run_queue_in_the_tenant_partition(method):
    options = _launch(method, ON_RUN_QUEUE[method])
    assert options["queue_name"] == RUN_QUEUE_NAME
    assert options["queue_partition_key"] == TENANT


def test_kb_ingest_keeps_its_own_partitioned_queue():
    options = _launch("launch_kb_ingest", OWN_QUEUE["launch_kb_ingest"])
    assert options["queue_partition_key"] == kb_ingest_partition_key(TENANT, "kb1")


@pytest.mark.parametrize("method", sorted(ON_RUN_QUEUE))
def test_an_enqueue_without_a_tenant_fails_instead_of_queueing(method):
    with pytest.raises(ValueError, match="tenant"):
        _launch(method, ON_RUN_QUEUE[method], tenant_id="")
