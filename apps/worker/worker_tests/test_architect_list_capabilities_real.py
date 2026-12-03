"""`architect.list_capabilities` against the real capability registry: the listing the Architect reads is paged and
summarised, and no page of it, nor any entry asked for by id, is ever cut off by the tool result bound."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import text

from eap_db.testing import delete_tenant_rows
from eap_api.services import architect as architect_service
from eap_run_store import RunStore
from eap_worker import architect_tools
from eap_worker import control_bridge as bridge
from worker_tests.subscription_api import api  # noqa: F401 - fixture


def size(result) -> int:
    return len(json.dumps(result, default=str).encode())


@pytest.fixture
def architect_run(worker, tenant, api, monkeypatch):  # noqa: F811
    """A live run of the tenant's seeded Architect against the real API: its id."""
    monkeypatch.setenv("EAP_ALLOWED_MODELS", "test:*,litellm:seed-model")
    monkeypatch.setattr(architect_service, "seed_model", lambda: "litellm:seed-model")
    bridge.reset_cache()
    try:
        seeded, _ = architect_service.ensure_seed(worker.engine, tenant, "user-1")
        run_id = uuid.uuid4()
        RunStore(worker.engine).create_run(tenant, uuid.UUID(seeded["architect_agent_id"]), 1, "hi", run_id)
        yield str(run_id)
    finally:
        bridge.reset_cache()
        with worker.engine.begin() as conn:
            conn.execute(text("DELETE FROM runs WHERE tenant_id = :t"), {"t": tenant})
            delete_tenant_rows(conn, tenant, "agent_versions", "agents")


def full_registry(tenant: str, run_id: str, **args) -> dict:
    return asyncio.run(bridge.call_control(
        tenant, run_id, "capability.list", args, max_bytes=architect_tools.MAX_REGISTRY_BYTES))


def pages(tenant: str, run_id: str, **filters) -> list[dict]:
    found: list[dict] = []
    offset = 0
    while offset is not None:
        page = asyncio.run(architect_tools.list_capabilities(tenant, run_id, offset=offset, **filters))
        assert "error" not in page and "truncated" not in page, page
        assert size(page) <= bridge.MAX_RESULT_BYTES
        assert page["next_offset"] is None or page["next_offset"] > offset
        found.append(page)
        offset = page["next_offset"]
    return found


def test_the_unfiltered_listing_arrives_whole_in_pages(tenant, architect_run):
    whole = full_registry(tenant, architect_run)
    assert size(whole) > bridge.MAX_RESULT_BYTES  # the regression: the raw answer cannot be handed to the model
    listed = pages(tenant, architect_run)
    ids = [e["id"] for p in listed for e in p["entries"]]
    assert ids == [e["id"] for e in whole["entries"]] and len(ids) == len(set(ids))
    assert all(p["total"] == whole["total"] and p["matched"] == len(ids) for p in listed)
    assert [g["id"] for g in listed[0]["known_gaps"]] == [g["id"] for g in whole["known_gaps"]]
    assert all("known_gaps" not in p for p in listed[1:])  # said once
    assert all("your_own_tool" in p["details"] and "cannot be granted" in p["details"] for p in listed)
    own = asyncio.run(architect_tools.get_capability(tenant, architect_run, "tool.architect.save_agent"))["entry"]
    assert "cannot be granted" in own["usage_note"]
    by_id = {e["id"]: e for e in whole["entries"]}
    for entry in (e for p in listed for e in p["entries"]):
        real = by_id[entry["id"]]
        assert entry["status"] == real["status"]
        assert 0 < len(entry["summary"]) <= architect_tools.SUMMARY_CHARS and "\n" not in entry["summary"]
        assert entry.get("requires_approval", False) == real["requires_approval"]
        own = real["scope"] == "architect_only"
        control = real["scope"] == "control"
        assert entry.get("your_own_tool", False) is own and entry.get("control_operation", False) is control
        if own or control:  # the flag would read as "the Architect cannot do this"
            assert "writable_by_architect" not in entry
        else:
            assert entry.get("writable_by_architect", True) == real["writable_by_architect"]
        assert "description" not in entry and "limits" not in entry  # details are asked for by id


def test_filters_still_apply_and_an_offset_past_the_end_is_empty(tenant, architect_run):
    listed = pages(tenant, architect_run, kind="step")
    assert listed[0]["matched"] == full_registry(tenant, architect_run, kind="step")["matched"] > 0
    assert all(e["id"].startswith("step.") for p in listed for e in p["entries"])
    past = asyncio.run(architect_tools.list_capabilities(tenant, architect_run, offset=100_000))
    assert (past["entries"], past["next_offset"]) == ([], None)


def test_every_capability_can_be_read_in_full_by_id(tenant, architect_run):
    whole = full_registry(tenant, architect_run, include_schemas=True)
    largest = max(whole["entries"], key=size)
    got = asyncio.run(architect_tools.get_capability(tenant, architect_run, largest["id"]))
    assert "truncated" not in got and got["entry"]["id"] == largest["id"], got
    # The biggest entry with every known gap beside it still fits, so no entry's detail can be cut off.
    assert size(largest) + size(whole["known_gaps"]) + 1024 < bridge.MAX_RESULT_BYTES


def test_the_bridge_does_not_offer_the_raw_listing(tenant, architect_run):
    """`control__capability_list` would hand the model the cut-off listing; `architect.list_capabilities` is the one."""
    catalog = asyncio.run(bridge.fetch_catalog(tenant, architect_run))
    names = {t.name for t in catalog}
    assert "capability.list" not in names and "capability.get" in names
