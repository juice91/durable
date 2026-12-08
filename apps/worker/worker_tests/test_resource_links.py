"""What the worker creates is linked in the policy engine (docs/iam.md, "Who links a new resource"): the Architect's
saves and schedules, with the owner the API would name for the same run."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text

from eap_db.testing import delete_tenant_rows
from eap_iam import PolicyUnavailable, ResourceRef
from eap_iam.testing import FakePolicyEngine
from eap_run_store import ApiKeyStore, RunActor
from eap_worker import architect_tools, grants
from eap_worker.architect_tools import publish_workflow_sync, save_agent, save_workflow, set_workflow_schedule
from worker_tests.conftest import APP_DB_URL
from worker_tests.test_architect_tools import agent_spec, allowlist, run


class Recorder(FakePolicyEngine):
    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.linked: list[tuple[str, str, str, str | None]] = []

    async def register_resource(self, resource: ResourceRef, creator=None, parent=None) -> None:
        if self.fail:
            raise PolicyUnavailable("openfga POST write -> HTTP 503")
        self.linked.append((resource.tenant_id, resource.kind, str(resource.id), creator))


@pytest.fixture(scope="module")
def engine():
    eng = create_engine(APP_DB_URL)
    yield eng
    eng.dispose()


@pytest.fixture
def tenant(engine):
    tenant_id = f"t_{uuid.uuid4().hex[:10]}"
    yield tenant_id
    with engine.begin() as conn:
        delete_tenant_rows(
            conn, tenant_id, "workflow_schedules", "agent_versions", "agents", "workflow_versions", "workflows", "runs",
            "api_keys",
        )


@pytest.fixture
def policy():
    recorder = Recorder()
    grants.set_policy_engine(recorder)
    yield recorder
    grants.set_policy_engine(None)


def a_run(engine, tenant: str, actor: RunActor | None) -> str:
    from eap_run_store import RunStore

    run_id = uuid.uuid4()
    RunStore(engine).create_tool_run(tenant, "clock.now", "{}", run_id, actor=actor)
    return str(run_id)


def person(subject: str = "zitadel:ann") -> RunActor:
    return RunActor(kind="user", subject=subject, on_behalf_of=subject, roles=("editor",))


def row_id(engine, tenant: str, table: str, slug: str) -> str:
    with engine.connect() as conn:
        return str(conn.execute(
            text(f"SELECT id FROM {table} WHERE tenant_id = :t AND slug = :s"), {"t": tenant, "s": slug}
        ).scalar_one())


def save(engine, tenant, run_id, **over):
    return run(save_agent(engine, tenant, agent_spec(**over), allowlist=allowlist(), run_id=run_id))


def test_a_saved_agent_is_linked_with_the_person_of_the_run_as_owner(engine, tenant, policy):
    saved = save(engine, tenant, a_run(engine, tenant, person()))
    assert saved["status"] == "draft", saved
    assert policy.linked == [(tenant, "agent", row_id(engine, tenant, "agents", saved["id"]), "zitadel:ann")]


def test_a_later_save_links_again_but_makes_nobody_an_owner(engine, tenant, policy):
    saved = save(engine, tenant, a_run(engine, tenant, person()))
    again = save(engine, tenant, a_run(engine, tenant, person("zitadel:bob")), id=saved["id"], instructions="Better.")
    assert again["status"] == "draft", again
    agent = row_id(engine, tenant, "agents", saved["id"])
    assert policy.linked[1:] == [(tenant, "agent", agent, None)]


def test_a_run_nobody_started_links_without_an_owner(engine, tenant, policy):
    save(engine, tenant, a_run(engine, tenant, RunActor(kind="service", subject="sched-1")))
    save(engine, tenant, None, name="Other")
    assert [creator for *_, creator in policy.linked] == [None, None]


@pytest.mark.parametrize("owner", ["zitadel:eve", None], ids=["personal-key", "tenant-key"])
def test_a_keys_run_owns_as_the_api_names_it(engine, tenant, policy, owner):
    key = ApiKeyStore(engine).create(
        tenant, created_by="zitadel:admin", name="k", scopes=["mcp", "manage"], owner_subject=owner,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    ).record.id
    actor = (
        RunActor(kind="user", subject=owner, on_behalf_of=owner, roles=("editor",), key_id=key)
        if owner else RunActor(kind="api_key", subject=key, key_id=key)
    )
    save(engine, tenant, a_run(engine, tenant, actor))
    assert policy.linked[0][3] == (owner or key)


def test_a_refused_save_links_nothing(engine, tenant, policy):
    refused = save(engine, tenant, None, id="architect")
    assert refused["error"]["code"] == "reserved_id"
    assert policy.linked == []


def test_an_engine_that_cannot_answer_never_loses_the_agent(engine, tenant, caplog):
    grants.set_policy_engine(Recorder(fail=True))
    try:
        saved = save(engine, tenant, a_run(engine, tenant, person()))
    finally:
        grants.set_policy_engine(None)
    assert saved["status"] == "draft", saved
    assert row_id(engine, tenant, "agents", saved["id"])
    assert "resource not linked" in caplog.text and "HTTP 503" in caplog.text


def workflow_spec():
    return {"name": "Digest", "steps": [{"kind": "tool", "id": "stamp", "tool": "clock.now"}]}


def test_a_saved_workflow_and_its_new_schedule_are_linked(engine, tenant, policy):
    run_id = a_run(engine, tenant, person())
    saved = run(save_workflow(engine, tenant, workflow_spec(), allowlist=allowlist(), run_id=run_id))
    assert saved["status"] == "draft", saved
    workflow = row_id(engine, tenant, "workflows", saved["id"])
    assert policy.linked == [(tenant, "workflow", workflow, "zitadel:ann")]
    published = publish_workflow_sync(engine, tenant, saved["id"])
    assert "error" not in published, published
    made = run(set_workflow_schedule(
        engine, tenant, saved["id"], "create", name="daily", cron="0 9 * * *", input={"input": "go"},
        run_id=run_id))
    assert made.get("status") == "created", made
    assert policy.linked[1:] == [(tenant, "schedule", made["schedule_id"], "zitadel:ann")]
    paused = run(set_workflow_schedule(engine, tenant, saved["id"], "pause", name="daily", run_id=run_id))
    assert paused["status"] == "paused" and len(policy.linked) == 2


def test_the_registered_schedule_tool_links_what_it_creates(engine, tenant, policy, monkeypatch):
    """The gated tool calls the sync function through the side-effect store: it links too."""
    created = {"status": "created", "schedule_id": str(uuid.uuid4())}

    async def gated(ctx, fn, *args, **kwargs):
        return created

    monkeypatch.setattr(architect_tools, "_gated", gated)
    monkeypatch.setattr(architect_tools, "_engine", lambda: engine)
    run_id = a_run(engine, tenant, person())
    ctx = SimpleNamespace(deps=SimpleNamespace(tenant_id=tenant, run_id=uuid.UUID(run_id)))
    assert asyncio.run(architect_tools._set_workflow_schedule(ctx, "w", "create", name="n", cron="0 9 * * *")) == created
    assert policy.linked == [(tenant, "schedule", created["schedule_id"], "zitadel:ann")]
