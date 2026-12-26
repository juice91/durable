"""AgentService, RequestContextService, ToolService, ProcessorService and ModelService with fake collaborators."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from eap_api.services import agents as agents_module
from eap_api.services.agents import AgentService, ToolRefusal, builtin_role, refuse_architect_tools
from eap_api.services.errors import Conflict, InvalidInput, NotFound, Unavailable
from eap_api.services.models import ModelService
from eap_api.services.processors import ProcessorService, ResultsCursor
from eap_api.services.tools import ToolService, canonical_json
from eap_run_store import RunIdConflict
from eap_run_store.revisions import RevisionMismatch
from eap_schemas import AgentSpec
from eap_schemas.tools import TOOL_DECLARATIONS

TENANT = "t1"
SPEC = AgentSpec.model_validate({"name": "a", "instructions": "hi", "model": {"provider": "test", "name": "echo"}})


def agent_row(**over):
    row = {"id": uuid.uuid4(), "name": "a", "draft_spec": SPEC.model_dump(mode="json"), "archived": False,
           "builtin": False, "slug": None, "revision": 3}
    return SimpleNamespace(**{**row, **over})


def service_with(agent):
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = agent
    return AgentService(db), db


def test_unknown_agent_is_not_found_with_the_plain_body():
    svc, _ = service_with(None)
    with pytest.raises(NotFound) as info:
        svc.get(TENANT, uuid.uuid4())
    assert info.value.detail_object == "Agent not found"


def test_builtin_role_names_the_architect_and_hides_drafters():
    assert builtin_role(agent_row()) is None
    assert builtin_role(agent_row(builtin=True, slug="architect")) == "architect"
    assert builtin_role(agent_row(builtin=True, slug="x-drafter")) == "drafter"


def test_non_builtin_agent_may_not_list_architect_tools():
    spec = SPEC.model_copy(update={"tools": ["architect.publish"]})
    with pytest.raises(ToolRefusal) as info:
        refuse_architect_tools(spec, builtin=False)
    assert info.value.detail_object["code"] == "tool_not_allowed" and info.value.detail_object["tools"] == ["architect.publish"]


def test_patch_with_a_stale_revision_is_the_mismatch_conflict_with_the_current_agent(monkeypatch):
    monkeypatch.setattr(agents_module, "_latest_version", lambda db, agent_id: None)
    svc, _ = service_with(agent_row(revision=5))
    with pytest.raises(Conflict) as info:
        svc.patch(TENANT, uuid.uuid4(), SPEC, expected_revision=4)
    assert info.value.code == "revision_mismatch" and info.value.current_revision == 5
    assert info.value.current["revision"] == 5


def test_patch_loses_a_race_when_the_guarded_update_finds_the_row_moved(monkeypatch):
    monkeypatch.setattr(agents_module, "_latest_version", lambda db, agent_id: None)
    monkeypatch.setattr(agents_module, "bump_row", lambda *a: (_ for _ in ()).throw(RevisionMismatch(4)))
    svc, db = service_with(agent_row(revision=3))
    with pytest.raises(Conflict) as info:
        svc.patch(TENANT, uuid.uuid4(), SPEC, expected_revision=3)
    assert info.value.code == "revision_mismatch"
    db.rollback.assert_called_once()


def test_patch_without_if_match_replaces_the_draft(monkeypatch):
    monkeypatch.setattr(agents_module, "_latest_version", lambda db, agent_id: None)
    monkeypatch.setattr(agents_module, "bump_row", lambda *a: None)
    row = agent_row()
    svc, db = service_with(row)
    body, revision = svc.patch(TENANT, uuid.uuid4(), SPEC.model_copy(update={"name": "b"}), None)
    assert row.name == "b" and body["name"] == "b" and revision == 3
    db.commit.assert_called_once()


def test_a_refused_definition_operation_rolls_back(monkeypatch):
    def refuse(*a, **k):
        raise Conflict("nope")

    monkeypatch.setattr(agents_module, "publish_agent", refuse)
    svc, db = service_with(agent_row())
    with pytest.raises(Conflict):
        svc.publish(TENANT, "u", uuid.uuid4())
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_compare_names_a_missing_draft_and_a_missing_version():
    svc, db = service_with(agent_row(draft_spec=None))
    with pytest.raises(NotFound, match="no draft"):
        svc.compare(TENANT, uuid.uuid4(), "draft", "draft")
    svc, db = service_with(agent_row())
    db.query.return_value.filter.return_value.first.side_effect = [agent_row(), None]
    with pytest.raises(NotFound, match="Version 9 not found"):
        svc.compare(TENANT, uuid.uuid4(), 9, "draft")


# -- tools -------------------------------------------------------------------------------------


def tool_service(store=None, launcher=None):
    return ToolService(store or MagicMock(), launcher or MagicMock())


def test_tool_catalog_and_unknown_tool():
    svc = ToolService()
    listing = svc.list()
    assert listing and {"id", "allowed", "input_schema"} <= set(listing[0])
    with pytest.raises(NotFound):
        svc.get("nope")
    with pytest.raises(NotFound):
        tool_service().start_run(TENANT, "nope", {}, None)


def test_tool_input_error_never_echoes_the_rejected_value():
    from eap_schemas.tools import TOOL_DECLARATIONS

    tool_id = next(iter(TOOL_DECLARATIONS))
    with pytest.raises(InvalidInput) as info:
        tool_service().start_run(TENANT, tool_id, {"definitely_not_a_field": "s3cret-value"}, None)
    assert "s3cret-value" not in repr(info.value.detail_object)
    assert all({"loc", "msg", "type"} == set(e) for e in info.value.detail_object)


def _first_valid_tool():
    from eap_schemas.tools import TOOL_DECLARATIONS

    return next(d for d in TOOL_DECLARATIONS.values() if _accepts_empty(d))


def _accepts_empty(declaration):
    try:
        declaration.input_model.model_validate({})
        return True
    except Exception:  # noqa: BLE001
        return False


def _run(tool_id, **over):
    return {"id": uuid.uuid4(), "kind": "tool", "tool_id": tool_id, "input": canonical_json({}), "traceparent": None,
            "status": "queued", "display_status": "queued", "error": None, "trace_id": None, **over}


def test_start_tool_run_hands_off_and_answers_the_run():
    declaration = _first_valid_tool()
    store, launcher = MagicMock(), MagicMock()
    store.create_tool_run.return_value = (uuid.uuid4(), True)
    store.get_run.return_value = _run(declaration.id, input=canonical_json(declaration.input_model.model_validate({}).model_dump(mode="json")))
    out = tool_service(store, launcher).start_run(TENANT, declaration.id, {}, None)
    assert out["kind"] == "tool" and out["status"] == "queued"
    launcher.launch_tool.assert_called_once()


def test_failed_hand_off_marks_the_run_failed_and_is_unavailable():
    declaration = _first_valid_tool()
    store, launcher = MagicMock(), MagicMock()
    store.create_tool_run.return_value = (uuid.uuid4(), True)
    store.get_run.return_value = _run(declaration.id, input=canonical_json(declaration.input_model.model_validate({}).model_dump(mode="json")))
    launcher.launch_tool.side_effect = RuntimeError("postgres://secret")
    with pytest.raises(Unavailable) as info:
        tool_service(store, launcher).start_run(TENANT, declaration.id, {}, None)
    assert "secret" not in info.value.message
    store.mark_enqueue_failed.assert_called_once()


def test_run_id_reuse_by_a_different_request_is_a_conflict():
    declaration = _first_valid_tool()
    store = MagicMock()
    store.create_tool_run.return_value = (uuid.uuid4(), False)
    store.get_run.return_value = _run(declaration.id, input="different")
    with pytest.raises(Conflict):
        tool_service(store).start_run(TENANT, declaration.id, {}, uuid.uuid4())
    store.create_tool_run.side_effect = RunIdConflict(uuid.uuid4())
    with pytest.raises(Conflict, match="already in use"):
        tool_service(store).start_run(TENANT, declaration.id, {}, uuid.uuid4())


def _secret_args(*names):
    return {"method": "GET", "url": "https://api.example.com/x",
            "headers": {f"X-{i}": f"secret:{n}" for i, n in enumerate(names)}}


def _grant_holder(*held):
    access = MagicMock(supports_grants=True)
    access.allowed.side_effect = lambda action, kind, rid: (action, kind) == ("grant_use", "secret") and rid in held
    return access


def _secret_run_service(access, *, created=True, stored=None):
    store, launcher = MagicMock(), MagicMock()
    store.create_tool_run.return_value = (uuid.uuid4(), created)
    args = _secret_args("mine", "theirs")
    input_json = canonical_json(TOOL_DECLARATIONS["http.request"].input_model.model_validate(args).model_dump(mode="json"))
    store.get_run.return_value = _run("http.request", input=input_json)
    store.get_grant_set.return_value = stored
    return ToolService(store, launcher, access), store, launcher, args


def test_a_tool_run_stores_the_secrets_its_starter_may_grant(monkeypatch):
    monkeypatch.setenv("EAP_IAM_POLICY", "openfga")  # no EAP_AGENT_GRANTS_ENFORCE: openfga enforces by default
    monkeypatch.delenv("EAP_AGENT_GRANTS_ENFORCE", raising=False)
    svc, store, _launcher, args = _secret_run_service(_grant_holder("mine"))
    run_id = uuid.uuid4()
    svc.start_run(TENANT, "http.request", args, run_id)
    assert store.create_tool_run.call_args.kwargs["grant_set"] == {
        "enforced": True, "subject": {"kind": "run", "id": str(run_id), "name": str(run_id)},
        "mcp_servers": [], "secrets": ["mine"], "unavailable": False,
    }


@pytest.mark.parametrize("enforce,supports", [("0", True), ("1", False)])
def test_a_tool_run_stores_no_grant_set_when_nothing_is_enforced(monkeypatch, enforce, supports):
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", enforce)
    access = _grant_holder("mine")
    access.supports_grants = supports
    svc, store, _launcher, args = _secret_run_service(access)
    svc.start_run(TENANT, "http.request", args, None)
    assert "grant_set" not in store.create_tool_run.call_args.kwargs
    assert all(c.args[0] != "grant_use" for c in access.allowed.call_args_list)


@pytest.mark.parametrize("policy,switch,stores", [
    ("openfga", None, True), ("openaccess", None, False), ("openfga", "0", False), ("openfga", "1", True),
])
def test_a_tool_run_grant_set_follows_the_policy_unless_the_switch_is_explicit(monkeypatch, policy, switch, stores):
    monkeypatch.setenv("EAP_IAM_POLICY", policy)
    if switch is None:
        monkeypatch.delenv("EAP_AGENT_GRANTS_ENFORCE", raising=False)
    else:
        monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", switch)
    svc, store, _launcher, args = _secret_run_service(_grant_holder("mine"))
    svc.start_run(TENANT, "http.request", args, uuid.uuid4())
    assert ("grant_set" in store.create_tool_run.call_args.kwargs) is stores


def test_a_retry_may_not_start_a_run_holding_secrets_the_caller_may_not_grant(monkeypatch):
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    stored = {"enforced": True, "secrets": ["mine"], "mcp_servers": []}
    svc, store, launcher, args = _secret_run_service(_grant_holder(), created=False, stored=stored)
    with pytest.raises(Conflict):
        svc.start_run(TENANT, "http.request", args, uuid.uuid4())
    store.requeue_after_enqueue_failure.assert_not_called()
    launcher.launch_tool.assert_not_called()
    svc, store, launcher, args = _secret_run_service(_grant_holder("mine"), created=False, stored=stored)
    svc.start_run(TENANT, "http.request", args, uuid.uuid4())
    launcher.launch_tool.assert_called_once()


# -- processors and models -----------------------------------------------------------------------


def test_processor_catalog_lists_limits_and_the_console_refuses_moderation_and_big_samples():
    svc = ProcessorService()
    assert svc.catalog()["items"] and svc.catalog()["limits"]["max_test_sample_bytes"] == 32 * 1024
    with pytest.raises(InvalidInput, match="larger than"):
        svc.test([], "x" * (32 * 1024 + 1))


def test_results_cursor_round_trips_and_refuses_a_foreign_token():
    cursor = ResultsCursor(datetime(2026, 1, 1, tzinfo=UTC), str(uuid.uuid4()), 4)
    assert ResultsCursor.decode(cursor.encode()) == cursor
    with pytest.raises(InvalidInput):
        ResultsCursor.decode("garbage")


def test_unknown_provider_is_not_found():
    with pytest.raises(NotFound, match="unknown provider"):
        ModelService().test_provider("nope")


def _connection_run_service(*, may_manage, rows=("crm",), created=True, stored=None):
    access = MagicMock(supports_grants=True)
    access.allowed.side_effect = lambda action, kind, rid: may_manage and (action, kind) == ("manage_connections", "tenant")
    store, launcher, connections = MagicMock(), MagicMock(), MagicMock()
    connections.get_by_name.side_effect = lambda tenant, name: SimpleNamespace(id=f"id-{name}") if name in rows else None
    store.create_tool_run.return_value = (uuid.uuid4(), created)
    args = {"method": "GET", "connection": "crm", "path": "/x"}
    input_json = canonical_json(TOOL_DECLARATIONS["http.request"].input_model.model_validate(args).model_dump(mode="json"))
    store.get_run.return_value = _run("http.request", input=input_json)
    store.get_grant_set.return_value = stored
    return ToolService(store, launcher, access, connections), store, args


@pytest.mark.parametrize(("may_manage", "rows", "granted"), [
    (True, ("crm",), ["id-crm"]), (False, ("crm",), None), (True, (), None),
])
def test_a_tool_run_through_a_connection_stores_its_id_for_who_may_manage_connections(
    monkeypatch, may_manage, rows, granted,
):
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    svc, store, args = _connection_run_service(may_manage=may_manage, rows=rows)
    svc.start_run(TENANT, "http.request", args, uuid.uuid4())
    grant_set = store.create_tool_run.call_args.kwargs["grant_set"]
    assert grant_set.get("connections") == granted and grant_set["secrets"] == []


def test_a_tool_run_with_a_stored_connection_grant_is_not_restarted_by_someone_without_the_right(monkeypatch):
    monkeypatch.setenv("EAP_AGENT_GRANTS_ENFORCE", "1")
    svc, _store, args = _connection_run_service(may_manage=False, created=False, stored={"connections": ["id-crm"]})
    with pytest.raises(Conflict):
        svc.start_run(TENANT, "http.request", args, uuid.uuid4())
