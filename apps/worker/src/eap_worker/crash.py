"""Env-controlled crash hook for crash-injection tests.

`EAP_CRASH_AT` names one point; when execution reaches it the process calls `os._exit(137)`
(no cleanup, no checkpoint, like `kill -9`):

- `model_request`: inside the DBOS model-request step, right after the first text delta of a
  model response has been published over NOTIFY (the stream has started, no final message is
  checkpointed yet). Only responses that stream text reach it; with the `test:ticket` model that
  is model request 1 (request 0 is a tool call). With `EAP_CRASH_GATE_FILE` set, the crashing
  worker waits (up to 60 s) for that file to exist before publishing the first delta
  (`crash_gate`), so a test can let a client subscribe first: a workflow stream subscribes to an
  agent step's child deltas only after polling its `step_started` (AGUI.15 scenario 5).
- `after_tool_call`: inside the `tickets.create` tool step, right after the external ticket
  service returned and before `side_effects.complete` and the DBOS step checkpoint (the side
  effect row stays `reserved`). Also inside an MCP tool step (eap_worker.mcp), right after the MCP
  server answered `tools/call`, at the same point relative to `side_effects.complete`. Also inside
  the platform `retrieve` call step (eap_worker.platform_tools), after the search and before the
  checkpoint; there it is filtered by `EAP_CRASH_EVENT_KEY` against `retrieve:offset:{n}` (n: the
  sources the run's earlier retrieve calls returned), so `retrieve:offset:[1-9]*` targets a later call.
- `after_agent_tool_call`: inside the call step of an agent run's side-effect built-in tool
  (eap_worker.guarded_call), right after the call returned and before `side_effects.complete`.
- `after_tool_run_call`: inside the `eap.tool_call` step of a tool test run (eap_worker.tool_run),
  right after the tool function returned and before its result is recorded (for a side-effecting
  tool: before `side_effects.complete` of the run's `{run_id}:tool` reservation; for any tool:
  before the step checkpoint). Recovery then ends a side-effecting tool run in `needs_attention`
  without calling the tool again, and simply re-runs a read-only one.
- `workflow_mid_step`: in a workflow run (eap_worker.workflow_run), right after a step's
  `step_started` event is recorded and before the step does its work (resolves an agent, calls a
  tool, waits, ...). Filtered like `after_event_write`: `EAP_CRASH_EVENT_KEY` is matched against
  `step:{step_id}:started`, so `step:approve*` targets one step.
- `after_workflow_tool_call`: inside a workflow tool step's `eap.workflow_tool_call` step, right
  after the tool returned and before its result is recorded (for a side-effecting tool: before
  `side_effects.complete` of the `{run_id}:{step_id}` reservation). Recovery then ends the run in
  `needs_attention` without calling the tool again; a read-only tool is simply called again.
  Filtered by `EAP_CRASH_EVENT_KEY` against `step:{step_id}:call`.
- `before_mcp_tool_call` / `after_mcp_tool_call`: inside a workflow `mcp_tool` step's
  `eap.workflow_mcp_call` step (eap_worker.workflow_mcp): after the side-effect reservation and before
  the request / after the server answered and before the reservation is completed. Recovery ends the
  run in `needs_attention` without calling the tool; a read-only tool (no reservation) is simply
  called again. Filtered by `EAP_CRASH_EVENT_KEY` against `step:{step_id}:call`.
- `after_child_run_insert`: inside a workflow agent step's `eap.workflow_resolve_agent` step,
  right after the child agent run row is inserted (naming the resolved agent version) and before
  the step's result is checkpointed. Recovery re-runs the step, finds the row and reuses ITS
  version (never re-resolving 'latest'). Filtered by `EAP_CRASH_EVENT_KEY` against
  `step:{step_id}:child`. A `workflow` step's `eap.workflow_resolve_child` has the same point, after its
  child workflow run row; recovery uses the version and input that row names.
- `after_child_workflow_start`: in a `workflow` step, right after the child's DBOS workflow was started and
  before the parent waits for it. Filtered like `after_child_run_insert`. Recovery resumes both workflows:
  one child run, one child workflow.
- `after_agent_tool_start` / `after_agent_tool_result` (agents as tools, eap_worker.agent_tools): in the
  caller's workflow, right after the child agent run's workflow was started / right after its result
  was awaited, and before the caller records `agent_tool_completed`. Filtered by `EAP_CRASH_EVENT_KEY`
  against `agent_tool:{tool_call_id}:started`. Recovery resumes both workflows: one child run, one
  completion event, one tool result.
- `after_workflow_tool_start` / `after_workflow_tool_result` (workflows as tools, eap_worker.workflow_tools): in the
  calling agent run, after the child workflow was started and after its result arrived, before the caller records either.
  Filtered by `EAP_CRASH_EVENT_KEY` against `workflow_tool:{tool_call_id}:started`.
- `foreach_refill` (LP.10): in a foreach step, right after the parent recorded the start of the
  item that refills the window (item i+c, after awaiting item i) and before it awaits the next
  item. Filtered by `EAP_CRASH_EVENT_KEY` against `loop:{S}:refill` (S: the refilled item's
  scope, e.g. `loop:each.3:refill`).
- `after_loop_tick` (LP.11): in a workflow run, right after `eap.workflow_loop_tick` was
  checkpointed and before the parent acts on it (starts the iteration, or the top-level agent or
  evaluate step). Filtered by `EAP_CRASH_EVENT_KEY` against `loop:{S}:tick` (S: the iteration about
  to start, e.g. `loop:lp.2:tick`) or `step:{step_id}:tick` before a top-level step. Recovery
  replays the recorded tick, so the run decides identically.
- `after_judge_call` (LP.14): in a workflow evaluate step, right after an `llm_judge`'s model step
  (`eap-judge__model.request`) was checkpointed and before `eap.workflow_judge_usage` writes its
  usage row. Filtered by `EAP_CRASH_EVENT_KEY` against `step:{step_id}:judge_{k}` (scoped in a
  loop body, e.g. `loop:refine.1:step:judge:judge_0`). Recovery replays the recorded response, so
  each judge key gets exactly one row.
- `workflow_sleeping`: in a workflow sleep step, right after `eap.workflow_sleep_begin` was
  checkpointed (the wake-up time is recorded) and before the wait starts. Filtered by
  `EAP_CRASH_EVENT_KEY` against `step:{step_id}:sleeping` (scoped in a loop body).
- `after_child_expire`: in a workflow step whose deadline passed, right after `eap.workflow_child_expire` asked the
  child to stop (its `cancel_requested` event) and before the cascade. Filtered by `EAP_CRASH_EVENT_KEY` against the
  child run id. Recovery cancels the child once and records the same outcome.
- `workflow_waiting`: in a workflow approval step, right after its `step_waiting` event is
  recorded and before the workflow starts waiting for the decision. Filtered by
  `EAP_CRASH_EVENT_KEY` against `step:{step_id}:waiting`.
- `input_processors` / `output_processors` (P0.17): inside an `eap.input_processors` /
  `eap.output_processors` step, right after the deterministic chain segment ran (off the event
  loop) and before the step's result is checkpointed. Recovery re-runs the segment on the same
  text and gets the same processed text.
- `moderation_request` (P0.17): inside the moderation model's request step
  (`eap-moderator__model.request`), right after the moderation model answered and before the step
  checkpoint. Recovery calls the moderation model again; its usage row is still written once, with
  the `processor_result` event that follows the step.
- `score_judge_request` (live LLM-judge scorers): inside the live judge's model request step
  (`eap-score-judge__model.request`), right after the judge answered and before the step checkpoint.
  Recovery calls the judge again; its score event and usage row are written once, and the budget
  counts the call once.
- `after_run_subscription_turn` / `before_run_subscription_start` (run subscriptions, eap_worker.run_subscriptions):
  inside `eap.run_subscriptions.deliver` right after a delivery committed its turn run, and in the tick workflow after
  that step is checkpointed and before any turn is enqueued. Recovery (or the next tick) enqueues the turn once.
- `after_agent_inbox_claim` (agent messages, eap_worker.agent_messages): inside `eap.agent_inbox`, right after the
  claim of at least one waiting message committed and before the step checkpoint. Recovery re-runs the step, which answers the
  same messages. Filtered by `EAP_CRASH_EVENT_KEY` against `inbox:{model request}`.
- `after_agent_question`: inside `eap.agent_ask`, right after the question was recorded and before the step
  checkpoint. Recovery re-runs the step, which finds it. Filtered by `EAP_CRASH_EVENT_KEY` against `tool:{call}`.
- `after_agent_message_turn` / `before_agent_message_start`: inside `eap.agent_messages.deliver` right after a
  follow-up turn committed, and in the tick workflow before any turn is enqueued. The turn is enqueued once.
- `after_check_budget` (AC.5): in the agent workflow, right after `eap.check_budget` for model
  request n was checkpointed and before that model request starts. Filtered by
  `EAP_CRASH_EVENT_KEY` against `budget:{n}`. Recovery replays the recorded decision (the step is
  not re-run), so the run decides identically.
- `after_event_write`: inside the `eap.append_event` DBOS step, right after the durable event
  committed to `eap_app` and before the step's checkpoint reaches `eap_dbos`. Only fires for
  events whose `event_key` matches the glob `EAP_CRASH_EVENT_KEY` (default `*`, i.e. the first
  event written, `start`).

- `kb_chunk` (RM.10): inside `eap.kb_chunk` (ingest) right after the chunk rows were upserted, and
  inside `eap.kb_copy` (reindex) right after the active chunks were copied, before the step
  checkpoint. Recovery re-runs the step; the upsert / copy is idempotent (no duplicate rows).
- `kb_batch_before_commit` (RM.10): inside `eap.kb_embed_batch`, after the embedding call returned
  and before the transaction that writes the vectors, the usage row and the `ingest_progress` event.
  Recovery embeds that batch again (one bounded duplicate provider call) and writes ONE usage row.
  Filtered by `EAP_CRASH_EVENT_KEY` against the batch key `embed:batch:{i}`.
- `kb_batch_after_commit` (RM.10): inside `eap.kb_embed_batch`, right after that transaction
  committed and before the step checkpoint. Recovery finds the batch's event and returns its counts
  without a provider call. Filtered like `kb_batch_before_commit`.
- `kb_embed_after_call` (P1.C5): inside `eap.kb_embed_call`, after the provider answered and before
  the step's checkpoint: recovery calls the provider once more (the call step re-executes). In the
  split layout `kb_batch_before_commit` / `kb_batch_after_commit` are inside `eap.kb_embed_write`
  (before / right after its transaction): recovery re-executes only the write, from the
  checkpointed vectors, without a provider call. Filtered like `kb_batch_before_commit`.
- `kb_extract_sandbox` (P1.A3): inside `eap.kb_extract_chunk`, right after the sandbox child
  returned a document and before the chunk rows are written. Recovery parses again (one more
  sandbox run) and writes the rows and the `extracted` event once.
- `kb_extract_chunk` (P1.A3): inside `eap.kb_extract_chunk`, right after the chunk rows and the
  `extracted` event (`extract:{doc_version}`) committed and before the step checkpoint. Recovery
  finds both and returns the same counts without parsing.
- `kb_before_finalize` / `kb_finalize` (RM.10): inside `eap.kb_finalize`, right before / right after
  the atomic version (or generation) switch transaction. Recovery re-runs the switch, which answers
  'already_active' when it had committed.

- `load_memory` (RM.12): inside `eap.load_memory`, right after the memory snapshot was read and
  before the step checkpoint. Recovery reads the snapshot again. (A memory turn's
  `update_working_memory` uses `after_tool_call`: right after its write, event and ledger row
  committed; recovery is answered from the ledger.)

- `load_system_context` (system-aware Architect): inside `eap.load_system_context`, right after the context was
  built and rendered and before the step checkpoint. Recovery builds it again (a registry that changed in between
  is seen), and every later replay of the recorded output renders the same bytes.

- `after_system_context`: in the workflow, right after `eap.load_system_context` and its `system_context_loaded`
  event were recorded. Recovery must not build the context again: the recorded output renders the same bytes,
  even if the registry changed in between.

- `observer_request` (RM.13): inside the observer's model request step
  (`eap-observer__model.request`), right after the observer model answered and before the step
  checkpoint (the run is already completed). Recovery calls the observer again; the observation,
  its event and its usage row are written once, by the write step that follows.
- `after_observation_write` (RM.13): inside `eap.memory_observe_write` / `eap.memory_reflect`,
  right after the observation (or reflection, or failure event) transaction committed and before
  the step checkpoint. Recovery re-runs the step: the slot answers `existing`, one row, one event,
  one usage row.
- `recall_embedding` (RM.14): inside `eap.memory_recall`, right after the query embedding returned
  and before the search and the `embed:recall:{turn}` event and usage transaction. Recovery
  re-runs the step (one bounded duplicate provider call): one event, one usage row, the same block.
- `after_memory_index` (RM.14): inside `eap.memory_index`, right after the index_turn transaction
  (rows, `embed:index:{turn}` event, usage row) committed and before the step checkpoint (the run
  is already completed). Recovery re-runs the step: index_turn answers `existing`, the event key
  exists, so one row per role, one event, one usage row.
- `output_candidate` (AC.4): in the agent run's workflow code, for a structured output candidate,
  after its model request step is checkpointed (and its output processors ran) and right before
  its `model:{n}:final` event is written. Filtered by `EAP_CRASH_EVENT_KEY` against
  `model:{n}:final`. Recovery replays the model step: one model_message event, the same object.

- `tool_approval_waiting` (AC.6): in the agent workflow, right after a gated tool call's
  `eap.tool_approval_begin` step (its `tool_approval_waiting` event and inbox row) is checkpointed
  and before the wait starts. Filtered by `EAP_CRASH_EVENT_KEY` against
  `tool:{tool_call_id}:approval:waiting`. Recovery replays the step (same deadline) and waits again.

- `eval_child_done` (AC.11): in the eval workflow (eap_worker.eval_run), right after a case's
  child agent run result was awaited (later children of the batch may still be running) and before
  its `eap.eval_score` step. Filtered by `EAP_CRASH_EVENT_KEY` against `position:{case position}`.
- `eval_case_scored` (AC.11): in the eval workflow, after a case's `eap.eval_score` step and judge
  model steps were checkpointed and before its `eap.eval_record_case` step. Filtered like
  `eval_child_done`. Recovery replays the recorded steps: one result row, one judge usage row per key.

`EAP_CRASH_MARKER`, if set, is a file path: the hook fires only while that file does not exist
and creates it before exiting, so a supervised worker that inherits the env crashes once and
then recovers instead of crash-looping.
"""

from __future__ import annotations

import fnmatch
import os
import sys
import time

CRASH_POINTS = frozenset(
    {
        "model_request",
        "after_tool_call",
        "after_tool_run_call",
        "after_agent_tool_call",
        "after_event_write",
        "workflow_mid_step",
        "after_workflow_tool_call",
        "before_mcp_tool_call",
        "after_mcp_tool_call",
        "workflow_waiting",
        "foreach_refill",
        "after_child_run_insert",
        "after_child_workflow_start",
        "after_agent_tool_start",
        "after_agent_tool_result",
        "after_workflow_tool_start",
        "after_workflow_tool_result",
        "input_processors",
        "output_processors",
        "moderation_request",
        "kb_chunk",
        "kb_batch_before_commit",
        "kb_batch_after_commit",
        "kb_embed_after_call",
        "kb_extract_sandbox",
        "kb_extract_chunk",
        "kb_before_finalize",
        "kb_finalize",
        "load_memory",
        "load_system_context",
        "after_system_context",
        "observer_request",
        "after_observation_write",
        "recall_embedding",
        "after_memory_index",
        "tool_approval_waiting",
        "eval_child_done",
        "eval_case_scored",
        "score_judge_request",
        "after_run_subscription_turn",
        "before_run_subscription_start",
        "after_agent_inbox_claim",
        "after_agent_question",
        "after_agent_message_turn",
        "before_agent_message_start",
    }
)


def crash_gate(name: str) -> None:
    """Block (up to 60 s) until EAP_CRASH_GATE_FILE exists, only in a worker set to crash at `name`
    with that variable set; a no-op otherwise (and in every non-test process)."""
    gate = os.environ.get("EAP_CRASH_GATE_FILE")
    if not gate or os.environ.get("EAP_CRASH_AT") != name:
        return
    marker = os.environ.get("EAP_CRASH_MARKER")
    if marker and os.path.exists(marker):
        return  # this worker already crashed once (a later run of the scenario): no gate
    deadline = time.monotonic() + 60
    while not os.path.exists(gate) and time.monotonic() < deadline:
        time.sleep(0.05)


def crash_point(name: str, *, event_key: str | None = None) -> None:
    target = os.environ.get("EAP_CRASH_AT")
    if target != name:
        return
    if event_key is not None and not fnmatch.fnmatchcase(event_key, os.environ.get("EAP_CRASH_EVENT_KEY", "*")):
        return
    marker = os.environ.get("EAP_CRASH_MARKER")
    if marker:
        try:
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return
        os.close(fd)
    print(f"eap-worker: EAP_CRASH_AT={name} reached (event_key={event_key}); exiting 137", file=sys.stderr, flush=True)
    os._exit(137)
