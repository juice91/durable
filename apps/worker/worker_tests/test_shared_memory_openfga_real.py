"""Shared memory over a REAL OpenFGA (the bootstrapped model): an agent granted `read` on a store recalls from it and
cannot write to it, one granted `write` can do both, and one with no grant gets nothing.

Needs Postgres and an OpenFGA: skipped unless `EAP_TEST_OPENFGA_URL` or `EAP_TEST_OPENFGA_DOCKER=1`."""

from __future__ import annotations

import asyncio
import dataclasses
import importlib.util
import uuid
from pathlib import Path

import pytest
from eap_iam import ACCESS_READ, ACCESS_WRITE, ResourceRef, UseGrant
from eap_iam_openfga.bootstrap import run as bootstrap_run
from eap_iam_openfga.client import OpenFgaClient
from eap_iam_openfga.engine import OpenFgaPolicy
from eap_iam_openfga.model import model_text
from eap_iam_openfga.settings import OpenFgaSettings

from eap_worker import grants
from worker_tests.test_shared_memory_run import SECRET_TEXT, call, make_store, records, sm_tenant, spec_with  # noqa: F401

_SERVER = Path(__file__).resolve().parents[3] / "plugins/iam-openfga/iam_openfga_tests/server.py"
_spec = importlib.util.spec_from_file_location("openfga_test_server", _SERVER)
assert _spec is not None and _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)
server = _module.server


@pytest.fixture
def policy(server, monkeypatch):
    url, key = server
    base = OpenFgaSettings(url=url, store_id="", preshared_key=key, timeout=10.0)
    result = asyncio.run(bootstrap_run(
        base, store_name=f"smem-{uuid.uuid4().hex[:8]}", model_text_=model_text(), store_id=None, dry_run=False
    ))
    settings = dataclasses.replace(base, store_id=result.store_id, model_id=result.model_id)
    engine = OpenFgaPolicy(OpenFgaClient(settings))
    grants.set_policy_engine(engine)
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    yield settings
    grants.set_policy_engine(None)


def test_read_grant_recalls_but_does_not_remember_and_no_grant_gets_nothing(worker, client, sm_tenant, policy):  # noqa: F811
    store_id = make_store(worker, sm_tenant)
    spec = spec_with((store_id, "read_write"))
    reader, writer, stranger = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    def grant(agent: uuid.UUID, access: str) -> None:
        # A client per event loop: the worker's own engine is used from the worker's loop.
        asyncio.run(OpenFgaPolicy(OpenFgaClient(policy)).grant_use(UseGrant(
            ResourceRef("agent", str(agent), sm_tenant), ResourceRef("memory_store", store_id, sm_tenant), access
        )))

    grant(writer, ACCESS_WRITE)
    grant(reader, ACCESS_READ)

    def run(agent, tool, args):
        return call(worker, client, sm_tenant, spec, tool, args, agent_id=agent)[1]["output"]

    remember = {"store": "facts", "content": SECRET_TEXT}
    assert "Saved record" in run(writer, "remember_shared_memory", remember)
    assert SECRET_TEXT in run(reader, "recall_shared_memory", {"query": "heron"})
    assert "not authorized to write memory store facts" in run(reader, "remember_shared_memory", remember)
    refused = run(stranger, "recall_shared_memory", {"query": "heron"})
    assert "not authorized to read memory store facts" in refused and SECRET_TEXT not in refused
    assert len(records(worker, sm_tenant, store_id)) == 1
