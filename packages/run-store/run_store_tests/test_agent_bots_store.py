"""Which of a tenant's agents are Bots: the spec that runs has a `bot` section."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from eap_run_store.agents import bot_agent_ids

BOT = {"name": "Bot", "bot": {}}
PLAIN = {"name": "Plain"}


@pytest.fixture
def make(engine, test_tenant):
    tenants = {test_tenant, f"other-{uuid.uuid4().hex[:8]}"}

    def agent(draft: dict | None, *versions: dict, archived: bool = False, tenant: str = test_tenant) -> str:
        agent_id = str(uuid.uuid4())
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO agents (id, tenant_id, name, draft_spec, archived, builtin, revision, created_at,"
                    " updated_at) VALUES (:id, :t, 'a', CAST(:d AS jsonb), :a, false, 1, now(), now())"
                ),
                {"id": agent_id, "t": tenant, "d": None if draft is None else json.dumps(draft), "a": archived},
            )
            for number, spec in enumerate(versions, start=1):
                conn.execute(
                    text(
                        "INSERT INTO agent_versions (id, agent_id, tenant_id, version, spec, spec_hash, created_at,"
                        " created_by) VALUES (:id, :a, :t, :v, CAST(:s AS jsonb), 'h', now(), 'u')"
                    ),
                    {"id": str(uuid.uuid4()), "a": agent_id, "t": tenant, "v": number, "s": json.dumps(spec)},
                )
        return agent_id

    agent.other = next(t for t in tenants if t != test_tenant)
    yield agent
    with engine.begin() as conn:
        for tenant in tenants:
            conn.execute(text("DELETE FROM agent_versions WHERE tenant_id = :t"), {"t": tenant})
            conn.execute(text("DELETE FROM agents WHERE tenant_id = :t"), {"t": tenant})


def ids(engine, tenant: str, archived: bool = False) -> set[str]:
    with engine.connect() as conn:
        return bot_agent_ids(conn, tenant, archived=archived)


def test_the_newest_published_version_decides_and_the_draft_only_without_one(make, engine, test_tenant):
    published = make(BOT, BOT)
    unmarked_in_draft = make(PLAIN, BOT)
    later_version = make(PLAIN, PLAIN, BOT)
    draft_only = make(BOT)
    make(BOT, PLAIN)  # marked in the draft only
    make(PLAIN, BOT, PLAIN)  # an older version was a Bot
    make(PLAIN)
    make(None)
    assert ids(engine, test_tenant) == {published, unmarked_in_draft, later_version, draft_only}


def test_it_is_scoped_to_the_tenant_and_to_the_archive(make, engine, test_tenant):
    mine = make(BOT, BOT)
    gone = make(BOT, BOT, archived=True)
    theirs = make(BOT, BOT, tenant=make.other)
    assert ids(engine, test_tenant) == {mine}
    assert ids(engine, test_tenant, archived=True) == {gone}
    assert ids(engine, make.other) == {theirs}
