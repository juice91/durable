"""`eap.load_system_context` against the real control plane: the layers the seeded Architect's run gets must be
the API's own, whole. A fake plane cannot catch a size or shape difference between what the API answers and what
the worker accepts."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

from sqlalchemy import text

from eap_api.services import architect as architect_service
from eap_run_store import RunStore
from eap_worker import control_bridge as bridge
from eap_worker import system_context as sc
from worker_tests.subscription_api import api  # noqa: F401 - fixture

NAME = "a resource name long enough to look like a real tenant's, number "


def populate(engine, tenant: str) -> None:
    """A tenant with a full tenant layer: ten agents and workflows listed line by line, thirty secret names."""
    with engine.begin() as conn:
        for i in range(12):
            conn.execute(text(
                "INSERT INTO agents (id, tenant_id, name, draft_spec, archived, builtin, created_at, updated_at)"
                " VALUES (:i, :t, :n, NULL, false, false, now(), now())"), {"i": str(uuid.uuid4()), "t": tenant, "n": f"{NAME}{i}"})
            conn.execute(text(
                "INSERT INTO workflows (id, tenant_id, name, draft_spec, archived, created_at, updated_at)"
                " VALUES (:i, :t, :n, NULL, false, now(), now())"), {"i": str(uuid.uuid4()), "t": tenant, "n": f"{NAME}{i}"})
        for i in range(30):  # names only are read; the ciphertext is never opened
            conn.execute(text(
                "INSERT INTO tenant_secrets (tenant_id, name, ciphertext, key_id, created_by)"
                " VALUES (:t, :n, :c, 'test', 'user-1')"),
                {"t": tenant, "n": f"a-long-enough-stored-value-name-{i}", "c": b"not-a-real-ciphertext"})


def test_the_seeded_architects_system_context_loads_whole(worker, tenant, api, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*,litellm:seed-model")
    monkeypatch.setattr(architect_service, "seed_model", lambda: "litellm:seed-model")
    bridge.reset_cache()
    try:
        seeded, _ = architect_service.ensure_seed(worker.engine, tenant, "user-1")
        populate(worker.engine, tenant)
        run_id = uuid.uuid4()
        RunStore(worker.engine).create_run(tenant, uuid.UUID(seeded["architect_agent_id"]), 1, "hi", run_id)

        with caplog.at_level(logging.WARNING):
            layers = asyncio.run(sc._layers(tenant, str(run_id)))
        assert layers.degraded == (), caplog.text
        assert "system_context_malformed" not in caplog.text
        assert layers.capabilities and layers.known_gaps is not None and layers.policies is not None
        assert layers.tenant is not None and layers.tenant.counts["workflows"] == 12

        answer = asyncio.run(bridge.call_control(tenant, str(run_id), "system.context", {}, max_bytes=sc.MAX_CONTEXT_BYTES))
        # The regression: the real answer is larger than what a model-facing tool result may be.
        assert len(json.dumps(answer).encode()) > bridge.MAX_RESULT_BYTES
    finally:
        bridge.reset_cache()
        with worker.engine.begin() as conn:
            conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant})
            for table in ("agent_versions", "agents", "workflows", "tenant_secrets"):
                conn.execute(text(f"DELETE FROM {table} WHERE tenant_id = :t"), {"t": tenant})
