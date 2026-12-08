"""A run an API key started writes only what the key may write, never what its creator may (docs/iam.md, "API keys in
the policy path"). A fake policy engine; no database."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from eap_iam import Decision, acting_key
from eap_run_store import RunActor

from eap_worker import read_only
from eap_worker.grants import set_policy_engine


class Engine:
    """Allows a person everything and a key what its `manage` scope covers (the shape of a real engine)."""

    def __init__(self) -> None:
        self.asked: list = []

    async def check(self, principal, action, resource):
        self.asked.append(principal)
        allowed = acting_key(principal) is None or bool({"manage", "architect"} & principal.scopes)
        return Decision(allowed=allowed, reason="t")


def record(scopes, *, revoked=False, agent_ids=None, owner=None):
    return SimpleNamespace(
        id="key1", scopes=tuple(scopes), agent_ids=agent_ids, workflow_ids=None, owner_subject=owner,
        revoked_at=datetime.now(timezone.utc) if revoked else None, expires_at=None,
    )


def read_only_for(monkeypatch, found, actor: RunActor) -> tuple[bool, Engine]:
    engine = Engine()
    set_policy_engine(engine)
    monkeypatch.setattr(read_only, "ApiKeyStore", lambda _e: SimpleNamespace(get=lambda tenant, key_id: found))
    rt = SimpleNamespace(engine=None, run_store=SimpleNamespace(get_run_actor=lambda *a: actor))
    try:
        return asyncio.run(read_only.run_is_read_only(rt, "t", str(uuid4()))), engine
    finally:
        set_policy_engine(None)


TENANT_KEY_RUN = RunActor(kind="api_key", subject="key1", on_behalf_of="admin-who-made-it", key_id="key1")


@pytest.mark.parametrize("found,expected", [
    (record(["agui:run"]), True),
    (record(["manage"]), False),
    (record(["manage"], revoked=True), True),
    (record(["manage"], agent_ids=("a1",)), True),  # a restricted key creates nothing
    (None, True),
])
def test_a_tenant_keys_run_is_asked_about_the_key(monkeypatch, found, expected):
    result, engine = read_only_for(monkeypatch, found, TENANT_KEY_RUN)
    assert result is expected
    assert all(p.kind == "api_key" and p.subject == "key1" for p in engine.asked)


def test_a_personal_keys_run_is_the_owner_narrowed_to_the_key(monkeypatch):
    actor = RunActor(kind="user", subject="eve", on_behalf_of="eve", roles=("viewer",), key_id="key1")
    result, _ = read_only_for(monkeypatch, record(["mcp", "manage"], owner="eve"), actor)
    assert result is True  # a viewer's key carries no write scope, whatever it was made with


def test_a_key_with_the_architect_scope_starts_an_editor_like_run(monkeypatch):
    # The architect scope creates definitions (drafts, cards); it is not read-only, and `mcp` beside it changes nothing.
    result, engine = read_only_for(monkeypatch, record(["mcp", "architect"]), TENANT_KEY_RUN)
    assert result is False
    assert all(p.kind == "api_key" and p.subject == "key1" for p in engine.asked)


def test_a_key_with_mcp_alone_is_still_read_only(monkeypatch):
    result, _ = read_only_for(monkeypatch, record(["mcp"]), TENANT_KEY_RUN)
    assert result is True
