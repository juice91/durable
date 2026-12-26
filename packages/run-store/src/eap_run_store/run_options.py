"""The column mapping of `eap_schemas.run_options.RunOptions`: storage, so it lives here.

`to_columns` and `from_columns` are inverse on a normalised value; `option_columns` is `to_columns` as insert values (SQL
NULL where a JSONB column has no value: Python None would bind as the JSON value `null`). `NOT_OPTIONS` names every other
`runs` column with the reason it is not an option; the guard test fails when a column is neither."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

from sqlalchemy import null

from eap_schemas.run_options import RunOptions

# Option name -> `runs` column. Every field of RunOptions is a column of the same name.
OPTION_COLUMNS: tuple[str, ...] = tuple(f.name for f in dataclasses.fields(RunOptions))

# JSONB options where an empty value is stored as NULL, like a run recorded before the option existed.
_EMPTY_IS_NULL = frozenset({"request_context", "model_settings", "client_context"})
_JSONB = frozenset(
    {"request_context", "client_context", "model_settings", "draft_spec", "client_tools", "client_tool_results"}
)

NOT_OPTIONS: dict[str, str] = {
    "id": "identity",
    "tenant_id": "identity: every query filters by it",
    "kind": "what the run is, set by the creator that knows it",
    "agent_id": "target of the run",
    "agent_version": "target of the run",
    "tool_id": "target of the run",
    "workflow_id": "target of the run",
    "workflow_version": "target of the run",
    "parent_run_id": "link to the parent run, set by the derived-run creators",
    "parent_step_id": "link to the parent step, set by the derived-run creators",
    "status": "lifecycle, written by set_status and its relatives",
    "input": "the run's input, an argument of every creator",
    "output": "result, written when the run ends",
    "error": "result, written when the run ends",
    "heartbeat_at": "bookkeeping",
    "created_at": "bookkeeping",
    "updated_at": "bookkeeping",
    "conversation_id": "conversation the turn belongs to, written by create_turn",
    "turn": "turn number, written by create_turn",
    "messages": "the run's own messages, written when it completes",
    "trace_id": "trace context of the creating request, an argument of the creators",
    "traceparent": "trace context of the creating request, an argument of the creators",
    "input_tokens": "usage totals, written when the run ends",
    "output_tokens": "usage totals, written when the run ends",
    "cost_usd": "usage totals, written when the run ends",
    "started_at": "bookkeeping, set once by mark_running",
    "finished_at": "bookkeeping, set when the run ends",
    "knowledge_base_id": "target of a kb_ingest or search-test run",
    "output_format": "result format, written when the run ends",
    "eval_suite_id": "target of an eval run",
    "eval_suite_hash": "target of an eval run, derived from its snapshot",
    "rerun_of": "provenance of a workflow run: the run it repeats",
    "schedule_id": "provenance of a workflow run: the schedule that started it",
    "trigger_id": "provenance of a workflow run: the webhook trigger that started it",
    "event_order_next": "event log counter",
    "appended": "marks a turn that holds appended messages, written by eap_run_store.appends",
    "principal": "who the run acts as: RunActor",
    "on_behalf_of": "who the run acts for: RunActor, a child copies its parent's",
    "started_by_kind": "kind of starter: RunActor",
    "actor_roles": "starting person's roles: RunActor, a child copies its parent's",
    "started_by_key": "starting API key: RunActor, a child copies its parent's",
    "grant_set": "what the run may use: computed once at its start (ensure_grant_set), never copied from a parent",
    "secret_names": "secrets the run tree has used: written by the guarded tool call, kept on the root run",
}


def to_columns(options: RunOptions) -> dict[str, Any]:
    """The option columns of `options` as plain values (None for no value), an empty context stored as None."""
    values: dict[str, Any] = {}
    for name in OPTION_COLUMNS:
        value = getattr(options, name)
        if name in _EMPTY_IS_NULL and not value:
            value = None
        values[name] = value
    return values


def from_columns(row: Mapping[str, Any]) -> RunOptions:
    """The options of a run row (`RunStore.get_run`'s dict, or any mapping with the option columns); a missing column
    reads as its default."""
    values = {name: row[name] for name in OPTION_COLUMNS if row.get(name) is not None}
    return RunOptions(**values)


def option_columns(options: RunOptions) -> dict[str, Any]:
    """`to_columns` as insert values: SQL NULL, not the JSON value `null`, for a JSONB column without a value."""
    values = to_columns(options)
    for name in _JSONB:
        if values[name] is None:
            values[name] = null()
    values["model_overridden"] = bool(values["model_overridden"])
    values["pause_after_each_step"] = bool(values["pause_after_each_step"])
    return values
