"""`AgentSpec.secrets` in the worker: a run of the agent holds its granted declared names, and the Architect's save
answer warns about the names the agent cannot use."""

from __future__ import annotations

import uuid

import pytest
from eap_db.testing import delete_tenant_rows
from eap_iam.testing import FakeGrantEngine
from eap_secrets import KEY_ENV, generate_key

from eap_run_store.secrets import SecretStore
from eap_schemas.architect import ArchitectAgentSpec
from eap_worker import grants
from eap_worker.architect_tools import save_agent
from worker_tests.conftest import APP_VERSION, enqueue_run, wait_terminal
from worker_tests.test_agent_grants import _grant
from worker_tests.test_architect_tools import agents_rows, allowlist, run
from worker_tests.workflow_run_helpers import cleanup_definitions, publish_agent


@pytest.fixture
def engine(monkeypatch):
    fake = FakeGrantEngine()
    grants.set_policy_engine(fake)
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    yield fake
    grants.set_policy_engine(None)


@pytest.fixture
def cleanup(worker):
    tenants: list[str] = []
    yield tenants
    for t in tenants:
        cleanup_definitions(worker.engine, t)
        with worker.engine.begin() as conn:
            delete_tenant_rows(conn, t, "tenant_secrets")


def test_a_run_of_an_agent_that_declares_a_secret_holds_its_grant(worker, client, tenant, engine, cleanup):
    cleanup.append(tenant)
    spec = {"spec_version": 1, "name": "Poster", "instructions": "Post it.", "model": {"provider": "test", "name": "echo"},
            "tools": [], "model_settings": {}, "secrets": ["crm_token"]}
    agent_id = publish_agent(worker.engine, tenant, spec)
    _grant(engine, "agent", agent_id, "secret", "crm_token")  # what an admin's publish writes
    run_id = enqueue_run(client, worker.run_store, tenant_id=tenant, spec=spec, app_version=APP_VERSION,
                         input_text="hello", agent_id=uuid.UUID(agent_id))
    done = wait_terminal(worker.run_store, tenant, run_id)
    assert done["status"] == "completed", done["error"]
    assert worker.run_store.get_grant_set(tenant, run_id)["secrets"] == ["crm_token"]


def _save(worker, tenant, **over):
    spec = ArchitectAgentSpec(**{"id": "poster", "name": "Poster", "instructions": "Use secret:prose_key.",
                                 "model": "test:echo", **over})
    result = run(save_agent(worker.engine, tenant, spec, allowlist=allowlist()))
    assert result["status"] == "draft", result
    return [w for w in result["warnings"] if "secret" in w.lower()]


def test_the_architects_save_keeps_secrets_and_warns(worker, tenant, engine, cleanup, monkeypatch):
    cleanup.append(tenant)
    monkeypatch.setenv(KEY_ENV, generate_key())
    from eap_secrets import load_keyring

    SecretStore(worker.engine, load_keyring()).put(tenant, "prose_key", "fake-not-a-real-credential", "test")

    (prose,) = _save(worker, tenant)
    assert prose.startswith("The instructions name secret `prose_key`")
    ghost, prose = _save(worker, tenant, secrets=("ghost",))
    assert ghost.startswith("Secret `ghost` does not exist yet") and "prose_key" in prose
    assert _save(worker, tenant) == [ghost, prose]  # a save that does not state them keeps them
    (row,) = agents_rows(worker.engine, tenant)
    assert row["draft_spec"]["secrets"] == ["ghost"]

    assert _save(worker, tenant, secrets=("prose_key",)) == []  # declared
    assert _save(worker, tenant, secrets=()) == [prose]
    _grant(engine, "agent", row["id"], "secret", "prose_key")
    assert _save(worker, tenant) == []  # already granted
    engine.grants.clear()
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "0")
    assert _save(worker, tenant) == []  # nothing would be refused
