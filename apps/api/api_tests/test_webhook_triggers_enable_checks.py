"""What `enable` and `update` of a webhook trigger refuse, in which order, and that the two methods the operation cards
share (`check_enable`, `preview_update`) say the same and write nothing. The refusals are the service's own: a card only asks
them early."""

from __future__ import annotations

import uuid

import pytest
from eap_api.services.errors import Conflict, Forbidden, InvalidInput, NotFound, Unavailable
from eap_api.services.secrets import sealed_secret_store
from eap_api.services.webhook_triggers import WebhookTriggerService
from eap_run_store import WebhookStore
from eap_run_store.secrets import SecretStore
from sqlalchemy import text
from sqlalchemy.orm import Session

from .run_helpers import requires_pg
from .test_webhooks_p1 import BASE, World, _env, world  # noqa: F401 - fixtures

pytestmark = requires_pg

API = "/api/v1/webhook-triggers"


def url(trigger: dict, tail: str = "") -> str:
    return f"{API}/{trigger['id']}{tail}"


def enable(world: World, headers, trigger: dict, **body):
    return world.client.post(url(trigger, "/enable"), json={"config_hash": trigger["config_hash"], "confirm": True, **body}, headers=headers)


def code_of(response) -> tuple[int, str]:
    return response.status_code, response.json().get("code")


def test_enable_refuses_in_its_order(world, monkeypatch):
    tenant, headers = world.tenant()
    trigger = world.create(headers, tenant, world.workflow(headers))
    missing = {"id": str(uuid.uuid4()), "config_hash": trigger["config_hash"]}
    assert code_of(enable(world, headers, missing)) == (404, "webhook_trigger_not_found")
    assert code_of(world.client.post(url(trigger, "/enable"), json={"config_hash": trigger["config_hash"]}, headers=headers)) == (422, "confirm_required")
    assert code_of(enable(world, headers, {**trigger, "config_hash": "0" * 64})) == (409, "config_hash_mismatch")
    # The hash is checked before the base URL, the base URL before the secrets.
    monkeypatch.delenv("EAP_WEBHOOK_BASE_URL")
    assert code_of(enable(world, headers, {**trigger, "config_hash": "0" * 64})) == (409, "config_hash_mismatch")
    assert code_of(enable(world, headers, trigger)) == (503, "webhook_base_url_unset")
    monkeypatch.setenv("EAP_WEBHOOK_BASE_URL", BASE)
    SecretStore(world.app.state.database_engine, None).delete(tenant, "hook-secret")
    assert code_of(enable(world, headers, trigger)) == (422, "secret_not_found")
    # The state is checked before the hash.
    assert world.client.post(url(trigger, "/archive"), headers=headers).status_code == 200
    assert code_of(enable(world, headers, {**trigger, "config_hash": "0" * 64})) == (409, "webhook_trigger_state")


def test_enable_request_does_not_ask_for_the_secret_approval_or_the_hash(world):
    tenant, headers = world.tenant()
    trigger = world.create(headers, tenant, world.workflow(headers))
    asked = world.client.post(url(trigger, "/enable-request"), headers=headers)
    assert asked.status_code == 200 and asked.json()["status"] == "pending_enable"
    assert code_of(world.client.post(url(trigger, "/enable-request"), headers=headers)) != (409, "webhook_trigger_state")  # pending may ask again
    world.client.post(url(trigger, "/archive"), headers=headers)
    assert code_of(world.client.post(url(trigger, "/enable-request"), headers=headers)) == (409, "webhook_trigger_state")


def test_update_refuses_in_its_order(world):
    tenant, headers = world.tenant()
    trigger = world.create(headers, tenant, world.workflow(headers))
    patch = lambda body, **h: world.client.patch(url(trigger), json=body, headers={**headers, **h})  # noqa: E731
    assert code_of(patch({})) == (422, "body_invalid")
    assert code_of(patch({"workflow_id": str(uuid.uuid4())})) == (422, "body_invalid")
    assert code_of(patch({"name": "bad name"})) == (422, "name_invalid")
    assert code_of(patch({"description": "x" * 501})) == (422, "description_invalid")
    assert code_of(patch({"tolerance_seconds": 5})) == (422, "tolerance_invalid")
    assert code_of(patch({"version": 99})) == (404, "version_not_found")
    assert code_of(patch({"description": "x"}, **{"If-Match": '"99"'})) == (412, "revision_mismatch")
    other = world.create(headers, tenant, trigger["workflow_id"])
    assert code_of(patch({"name": other["name"]})) == (409, "webhook_trigger_name_taken")
    world.client.post(url(trigger, "/archive"), headers=headers)
    assert code_of(patch({"description": "x"})) == (409, "webhook_trigger_archived")
    assert code_of(world.client.patch(f"{API}/{uuid.uuid4()}", json={"description": "x"}, headers=headers)) == (404, "webhook_trigger_not_found")


# ----------------------------------------------------------------------------------------------- the shared methods


class _Access:
    """An `Access` that may edit everything and grant no secret (an approver who is not an admin)."""

    def __init__(self, grants: bool) -> None:
        self.grants = grants

    def require(self, action, kind, resource_id) -> None:
        return None

    def allowed(self, action, kind, resource_id) -> bool:
        return self.grants or action != "grant_use"


def service(world: World, session: Session, grants: bool = True) -> WebhookTriggerService:
    engine = world.app.state.database_engine
    return WebhookTriggerService(WebhookStore(engine), session, engine, sealed_secret_store, BASE, _Access(grants))  # type: ignore[arg-type]


def row_of(world: World, trigger_id: str) -> dict:
    with world.app.state.database_engine.connect() as conn:
        found = conn.execute(text("SELECT status, revision, config_hash, description FROM webhook_triggers WHERE id = :i"),
                             {"i": trigger_id}).mappings().one()
    return dict(found)


def test_check_enable_returns_the_row_and_writes_nothing(world):
    tenant, headers = world.tenant()
    trigger = world.create(headers, tenant, world.workflow(headers))
    before = row_of(world, trigger["id"])
    with Session(world.app.state.database_engine) as session:
        svc = service(world, session)
        row = svc.check_enable(tenant, trigger["id"])
        assert row["id"] == trigger["id"] and row["status"] == "disabled"
        assert svc.check_enable(tenant, trigger["id"], config_hash_seen=trigger["config_hash"])["id"] == trigger["id"]
        with pytest.raises(Conflict) as stale:
            svc.check_enable(tenant, trigger["id"], config_hash_seen="0" * 64)
        assert stale.value.code == "config_hash_mismatch"
        with pytest.raises(NotFound):
            svc.check_enable(tenant, str(uuid.uuid4()))
    assert row_of(world, trigger["id"]) == before


def test_a_secret_needs_an_approver_who_may_grant_it_but_a_request_does_not(world):
    tenant, headers = world.tenant()
    trigger = world.create(headers, tenant, world.workflow(headers))
    with Session(world.app.state.database_engine) as session:
        svc = service(world, session, grants=False)
        with pytest.raises(Forbidden) as refused:
            svc.check_enable(tenant, trigger["id"])
        assert refused.value.code == "grant_approval_required"
        assert svc.check_enable(tenant, trigger["id"], for_request=True)["id"] == trigger["id"]


def test_preview_update_says_what_update_does_and_writes_nothing(world):
    tenant, headers = world.tenant()
    trigger = world.create(headers, tenant, world.workflow(headers))
    before = row_of(world, trigger["id"])
    with Session(world.app.state.database_engine) as session:
        svc = service(world, session)
        row, changes = svc.preview_update(tenant, trigger["id"], {"description": "a note", "tolerance_seconds": 120})
        assert row["config_hash"] == trigger["config_hash"]
        assert changes["description"] == "a note" and changes["tolerance_seconds"] == 120
        assert changes["config_hash"] != row["config_hash"]  # a grant field moved
        _, only_a_note = svc.preview_update(tenant, trigger["id"], {"description": "a note"})
        assert only_a_note["config_hash"] == row["config_hash"]  # not a grant field
        with pytest.raises(InvalidInput):
            svc.preview_update(tenant, trigger["id"], {"tolerance_seconds": 1})
        with pytest.raises(Conflict):
            svc.preview_update(tenant, trigger["id"], {"description": "x"}, expected_revision=99)
    assert row_of(world, trigger["id"]) == before
    updated = world.client.patch(url(trigger), json={"description": "a note", "tolerance_seconds": 120}, headers=headers).json()
    assert updated["config_hash"] == changes["config_hash"] and updated["tolerance_seconds"] == 120
