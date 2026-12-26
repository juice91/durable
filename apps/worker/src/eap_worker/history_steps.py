"""Which DBOS operations record text a person's memory can be in: the one list scrub on forget goes by.

A conversation turn's history holds memory text wherever a step's result carries it: the loaded notes and
observations, the recalled messages, what observation and reflection read and wrote, every model response (it holds the
note an `update_working_memory` call wrote), tool results and the processors' passes over them. `CARRIES_MEMORY` names
those steps and every other step that may record text; `CLEAN` the ones that record only ids, counts and codes, or the
turn's own text (which forgetting keeps, as in the application database).

**A new `@DBOS.step` goes into exactly one of the two** (worker_tests/test_history_steps.py fails until it does). An
operation neither list knows is treated as carrying memory, so a miss scrubs too much, never too little. A scrubbed
workflow is finished: nothing replays it."""

from __future__ import annotations

CARRIES_MEMORY = frozenset({
    # memory
    "eap.load_memory", "eap.memory_recall", "eap.memory_index", "eap.memory_observe", "eap.memory_observe_write",
    "eap.memory_reflect",
    # passes over model and tool text, tool calls and their approvals
    "eap.output_processors", "eap.output_processors_structured", "eap.step_processors", "eap.stream_processors",
    "eap.tool_approval_begin", "eap.tool_approval_decisions", "eap.tool_approval_deny", "eap.tool_approval_preflight",
    "eap.tool_call", "eap.check_tool", "eap.operation_assess",
    # agent tools and messages between agents
    "eap.agent_ask", "eap.agent_ask_person", "eap.agent_ask_poll", "eap.agent_inbox", "eap.agent_tool_cancel",
    "eap.agent_tool_resolve",
    # scoring and evaluation read the run's text
    "eap.load_scorers", "eap.score_judge_begin", "eap.score_judge_record", "eap.score_run", "eap.eval_aggregates",
    "eap.eval_create_children", "eap.eval_create_workflow_children", "eap.eval_record_case", "eap.eval_score",
    "eap.eval_stop_cases", "eap.start_eval_run",
    # workflow runs, tool runs and knowledge: never part of a conversation turn, listed so that none is assumed clean
    "eap.attachment_pdf_text", "eap.load_system_context", "eap.kb_chunk", "eap.kb_copy", "eap.kb_embed_batch",
    "eap.kb_embed_call", "eap.kb_embed_write", "eap.kb_extract_chunk", "eap.kb_extract_images", "eap.kb_finalize",
    "eap.kb_source_sync_segment", "eap.start_ingest", "eap.start_tool_run", "eap.start_workflow_run",
    "eap.workflow_approval_begin", "eap.workflow_approval_decision", "eap.workflow_approval_reminder",
    "eap.workflow_assess", "eap.workflow_child_close", "eap.workflow_child_deadline", "eap.workflow_child_expire",
    "eap.workflow_child_wait", "eap.workflow_evaluate_score", "eap.workflow_handoff", "eap.workflow_handoff_report",
    "eap.workflow_judge_usage", "eap.workflow_loop_tick", "eap.workflow_mcp_call", "eap.workflow_resolve_agent",
    "eap.workflow_resolve_child",
    "eap.workflow_sleep_begin", "eap.workflow_sleep_wait", "eap.workflow_step_begin", "eap.workflow_tool_call",
    "eap.workflow_tool_cancel", "eap.workflow_tool_resolve",
})

CLEAN = frozenset({
    # a turn's own input, history and bookkeeping
    "eap.start_run", "eap.input_processors", "eap.load_history", "eap.append_event", "eap.finish_run",
    "eap.check_budget", "eap.record_spans", "eap.workflow_clock", "eap.workflow_pause_cancel_check",
    "eap.eval_agent_archived", "eap.eval_workflow_archived", "eap.child_outcome",
    "eap.kb_mark_failed", "eap.kb_source_checkpoint", "eap.kb_source_finalize", "eap.kb_source_mark_failed",
    "eap.kb_source_start",
    # sweeps and ticks: ids and counts
    "eap.agent_messages.deliver", "eap.attachment_retention.batch", "eap.audit_retention.batch",
    "eap.cancel_reconcile.find", "eap.cancel_reconcile.finish", "eap.cancel_reconcile.spans",
    "eap.external_run_sweep.find", "eap.external_run_sweep.request", "eap.external_run_sweep.tidy",
    "eap.history_retention.batch", "eap.history_scrub.pass", "eap.iam_link_outbox.deliver",
    "eap.kb_original_sweep.batch", "eap.kb_original_sweep.mark",
    "eap.iam_link_reconcile.run", "eap.mcp_catalog_mirror.count_active",
    "eap.mcp_catalog_mirror.count_active_toolhive", "eap.mcp_catalog_mirror.fetch_page",
    "eap.mcp_catalog_mirror.fetch_toolhive", "eap.mcp_catalog_mirror.mark_removed",
    "eap.mcp_catalog_mirror.mark_removed_toolhive", "eap.mcp_catalog_mirror.upsert", "eap.mcp_runtime_sweep.run",
    "eap.memory_retention.batch", "eap.memory_retention.tenants", "eap.run_subscriptions.deliver",
    "eap.schedule_tick.fire", "eap.stranded_runs.find", "eap.stranded_runs.find_unhanded", "eap.stranded_runs.finish",
    "eap.stranded_runs.relaunch",
})

# Pydantic AI's DBOS operations are named after the agent (`eap-agent__...`).
_CARRYING_OPERATIONS = ("__model.request", "__model.request_stream", ".call_tool")
_CLEAN_OPERATIONS = (".get_tools", "__event_stream_handler", ".run_start_time")
# A child workflow's start is recorded in its parent under the child's workflow name, with no result of its own.
_CHILD_STARTS = frozenset({"eap.agent_run", "eap.memory_observe_run", "eap.score_judges", "eap.workflow_run"})


def carries_memory(name: str) -> bool:
    if name in CLEAN or name.endswith(_CLEAN_OPERATIONS):
        return False
    return True


def is_classified(name: str) -> bool:
    """Whether a recorded function name is one this module knows (DBOS's own operations count: they are scrubbed)."""
    known = name in CARRIES_MEMORY or name in CLEAN or name in _CHILD_STARTS
    return known or name.startswith("DBOS.") or name.endswith((*_CARRYING_OPERATIONS, *_CLEAN_OPERATIONS))


__all__ = ["CARRIES_MEMORY", "CLEAN", "carries_memory", "is_classified"]
