"""Guard: derived run ids cannot be introduced without the check that adopts them.

A run found under a derived id (a version 5 UUID) is adopted only after it is checked against what the producer would
create. So every producer is listed here with that check, and a caller's own `run_id` is a version 4 UUID
(`eap_schemas.run_ids`). A new `uuid5` call, a new caller of a producer, or a new request body with a `run_id` fails
these tests until it is registered with its check.

Static (source) tests: no database and no imports of the packages.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

API = "apps/api/src/eap_api"
WORKER = "apps/worker/src/eap_worker"
STORE = "packages/run-store/src/eap_run_store"
SCHEMAS = "packages/shared-schemas/src/eap_schemas"

# Every function that calls uuid5 / uuid3: True when what it derives is (or becomes) a run id.
DERIVATIONS: dict[str, bool] = {
    f"{API}/ag_ui/input.py::_derived": True,  # AG-UI agent turn ids (and thread conversation ids)
    f"{API}/routes/ag_ui_workflows.py::derive_workflow_run_id": True,
    f"{API}/services/agent_workflows.py::AgentWorkflowService._run_now": True,
    f"{API}/services/external_runs.py::ExternalRunService._start": True,
    f"{API}/services/webhook_ingest.py::run_id_for": True,
    f"{WORKER}/eval_run.py::eval_child_run_id": True,
    f"{WORKER}/schedule_tick.py::run_id_for": True,
    f"{STORE}/kb_source_launch.py::tool_run_id": True,
    f"{SCHEMAS}/agent_messages.py::follow_up_turn_run_id": True,
    f"{SCHEMAS}/agent_tools.py::agent_tool_child_run_id": True,
    f"{SCHEMAS}/run_subscriptions.py::subscription_turn_run_id": True,
    f"{SCHEMAS}/workflow_scope.py::scoped_child_run_id": True,
    f"{SCHEMAS}/workflow_tools.py::workflow_tool_child_run_id": True,
    # Not run ids.
    f"{API}/external_a2a/tasks.py::task_of": False,  # an A2A message id in an answer
    f"{WORKER}/kb_source_sync.py::start_step.work": False,  # a sync row id
    f"{STORE}/kb_source_launch.py::launch_sync": False,  # a sync row id
    f"{STORE}/spans.py::external_run_id": False,  # groups external trace spans; never a `runs` row
    f"{SCHEMAS}/agent_messages.py::message_id": False,
    f"{SCHEMAS}/agent_messages.py::notice_id": False,
    f"{SCHEMAS}/agent_messages.py::reply_id": False,
    f"{SCHEMAS}/run_subscriptions.py::child_subscription_id": False,
}

# The functions (and local wrappers) that return a derived run id.
PRODUCERS = (
    "_derived", "derive_agent_run_id", "derive_workflow_run_id", "run_id_for", "eval_child_run_id", "tool_run_id",
    "follow_up_turn_run_id", "agent_tool_child_run_id", "child_run_id", "subscription_turn_run_id",
    "scoped_child_run_id", "workflow_tool_child_run_id", "derive_append_run_id",
)

Check = tuple[str, str]  # (the function that adopts, a text its source must contain)

_WORKFLOW_START: Check = (f"{API}/services/workflow_runs.py::WorkflowRunService.start", 'run["parent_run_id"] is not None')

# (producer, caller) -> the check on what is found under the id; None: the caller only names or reads it.
CALLERS: dict[tuple[str, str], Check | None] = {
    ("_derived", f"{API}/ag_ui/input.py::derive_agent_run_id"): None,  # a wrapper, itself a producer
    ("_derived", f"{API}/ag_ui/input.py::derive_conversation_id"): None,  # a conversation id
    ("derive_agent_run_id", f"{API}/routes/ag_ui.py::_prepare_post"): (
        f"{API}/routes/ag_ui.py::_prepare_post", "require_own_turn("),
    ("_derived", f"{API}/ag_ui/append.py::derive_append_run_id"): None,  # a wrapper, itself a producer
    # The turn of an AG-UI append: a row found under the id is a retry only with the same request in the same thread.
    ("derive_append_run_id", f"{API}/routes/ag_ui.py::_append"): (
        f"{STORE}/store.py::RunStore.append_messages", 'stored.get("fingerprint") != write.fingerprint'),
    ("derive_workflow_run_id", f"{API}/routes/ag_ui_workflows.py::_prepare_post"): (
        f"{API}/routes/ag_ui_workflows.py::_prepare_post", "require_thread_run("),
    ("derive_workflow_run_id", f"{API}/routes/ag_ui_workflows.py::_thread_json"): None,  # the thread GET
    ("run_id_for", f"{API}/services/webhook_ingest.py::WebhookIngestService.handle"): _WORKFLOW_START,
    ("run_id_for", f"{WORKER}/schedule_tick.py::_fire"): (f"{WORKER}/schedule_tick.py::_fire", "create_scheduled_run("),
    ("eval_child_run_id", f"{WORKER}/eval_run.py::create_children_step.work"): (
        f"{WORKER}/eval_run.py::create_children_step.work", "create_eval_child_run("),
    ("eval_child_run_id", f"{WORKER}/eval_run.py::create_workflow_children_step.work"): (
        f"{WORKER}/eval_run.py::create_workflow_children_step.work", "create_eval_workflow_child_run("),
    ("tool_run_id", f"{WORKER}/kb_source_tools.py::kb_source_sync"): (
        f"{STORE}/kb_source_launch.py::launch_sync", "existing.parent_run_id"),
    ("follow_up_turn_run_id", f"{STORE}/agent_messages.py::AgentMessageStore.reopen"): (
        f"{STORE}/agent_messages.py::AgentMessageStore.reopen", "session.get(RunModel, turn_id) is not None"),
    ("follow_up_turn_run_id", f"{STORE}/agent_messages.py::AgentMessageStore.wake_parent"): (
        f"{STORE}/agent_messages.py::AgentMessageStore.wake_parent", "session.get(RunModel, turn_id) is not None"),
    ("agent_tool_child_run_id", f"{WORKER}/agent_tools.py::child_run_id"): None,  # a wrapper, itself a producer
    # Names the child of a failed hand-off in the tool result; `call_agent` created (and checked) it.
    ("agent_tool_child_run_id", f"{WORKER}/workflow_management.py::hand_to_architect"): None,
    # Reads what the hand-off's child run saved, after checking it is this call's child.
    ("agent_tool_child_run_id", f"{API}/services/agent_workflows.py::AgentWorkflowService._drafted_agents"): (
        f"{API}/services/agent_workflows.py::AgentWorkflowService._drafted_agents", 'run["parent_run_id"]'),
    ("child_run_id", f"{WORKER}/agent_tools.py::agent_tool_resolve_step"): (
        f"{WORKER}/agent_tools.py::agent_tool_resolve_step.work", "require_derived_run("),
    ("child_run_id", f"{WORKER}/workflow_run.py::resolve_agent_step"): (
        f"{WORKER}/workflow_run.py::resolve_agent_step.work", "require_derived_run("),
    ("child_run_id", f"{WORKER}/workflow_run.py::resolve_child_step"): (
        f"{WORKER}/workflow_run.py::resolve_child_step.work", "require_derived_run("),
    ("child_run_id", f"{WORKER}/workflow_run.py::_Interpreter.run_step"): None,  # names the child in step events
    ("scoped_child_run_id", f"{WORKER}/workflow_run.py::child_run_id"): None,  # a wrapper, itself a producer
    ("workflow_tool_child_run_id", f"{WORKER}/workflow_tools.py::workflow_tool_resolve_step"): (
        f"{WORKER}/workflow_tools.py::workflow_tool_resolve_step.work", "require_derived_run("),
    # Records the turn id in the ledger; the delivery is what creates (and checks) the turn.
    ("subscription_turn_run_id", f"{STORE}/run_subscriptions.py::RunSubscriptionStore.discover"): (
        f"{STORE}/run_subscriptions.py::RunSubscriptionStore.deliver_next",
        "session.get(RunModel, row.turn_run_id) is not None"),
}

# Producers that derive inline (their own caller), with their checks.
INLINE: dict[str, Check] = {
    f"{API}/services/agent_workflows.py::AgentWorkflowService._run_now": _WORKFLOW_START,
    f"{API}/services/external_runs.py::ExternalRunService._start": (
        f"{API}/services/external_runs.py::ExternalRunService._start", "self._require_claimed_run("),
}

# The store creators of derived child and scheduled runs check an existing row themselves.
STORE_CHECKS: dict[str, str] = {
    "create_child_agent_run": "_insert_derived_run(",
    "create_child_workflow_run": "_insert_derived_run(",
    "create_eval_child_run": "_insert_derived_run(",
    "create_eval_workflow_child_run": "_insert_derived_run(",
    "_insert_derived_run": "require_derived_run(",
    "create_scheduled_run": "require_derived_run(",
}


@cache
def _modules() -> dict[str, tuple[str, ast.Module]]:
    found = {}
    for pattern in ("apps/*/src", "packages/*/src", "plugins/*/src"):
        for source in ROOT.glob(pattern):
            for path in source.rglob("*.py"):
                text = path.read_text()
                found[path.relative_to(ROOT).as_posix()] = (text, ast.parse(text))
    return found


def _calls() -> list[tuple[str, str]]:
    """(called name, `path::function`) for every call in the source trees, import aliases undone."""
    found: list[tuple[str, str]] = []
    for path, (_, tree) in _modules().items():
        aliases = {
            a.asname: a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names if a.asname
        }

        def walk(node: ast.AST, stack: list[str]) -> None:
            for child in ast.iter_child_nodes(node):
                inner = stack
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    inner = [*stack, child.name]
                if isinstance(child, ast.Call):
                    func = child.func
                    name = getattr(func, "id", None) or getattr(func, "attr", None)
                    if name is not None:
                        found.append((aliases.get(name, name), f"{path}::{'.'.join(stack)}"))
                walk(child, inner)

        walk(tree, [])
    return found


def _source_of(site: str) -> str:
    path, qualname = site.split("::")
    text, node = _modules()[path]
    for name in qualname.split("."):
        node = next(
            n for n in ast.walk(node)
            if n is not node and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name
        )
    return ast.get_source_segment(text, node) or ""


def test_every_uuid5_derivation_is_registered():
    found = {site for name, site in _calls() if name in ("uuid5", "uuid3")}
    assert found == set(DERIVATIONS), (
        "register each uuid5 call in DERIVATIONS; a derived run id also needs its producer, callers and checks"
    )


def test_every_run_id_derivation_has_a_producer_or_an_inline_check():
    unplaced = [
        site for site, is_run in DERIVATIONS.items()
        if is_run and site.rsplit("::", 1)[1] not in PRODUCERS and site not in INLINE
    ]
    assert unplaced == []


def test_every_caller_of_a_derived_run_id_is_registered():
    found = {(name, site) for name, site in _calls() if name in PRODUCERS}
    assert found == set(CALLERS), "register each caller in CALLERS with the check on a run found under the id"


def test_every_registered_check_is_in_the_code():
    checks = {c for c in CALLERS.values() if c is not None} | set(INLINE.values())
    missing = [(site, text) for site, text in sorted(checks) if text not in _source_of(site)]
    assert missing == []
    store = f"{STORE}/store.py::RunStore."
    assert [name for name, text in STORE_CHECKS.items() if text not in _source_of(store + name)] == []


def test_a_request_body_run_id_is_a_client_run_id():
    """Every Pydantic model in the API with a UUID `run_id` field takes version 4 only."""
    wrong = []
    for path, (text, tree) in _modules().items():
        if not path.startswith(API + "/"):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef) or not any("BaseModel" in ast.unparse(b) for b in node.bases):
                continue
            for item in node.body:
                if isinstance(item, ast.AnnAssign) and getattr(item.target, "id", None) == "run_id":
                    annotation = ast.unparse(item.annotation)
                    if "UUID" in annotation:
                        wrong.append(f"{path}::{node.name}: {annotation}")
    assert wrong == [], "type a request body's run_id as eap_schemas.run_ids.ClientRunId"
