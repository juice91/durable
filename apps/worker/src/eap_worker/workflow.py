"""The durable agent run: one generic DBOSDurability agent driven by one DBOS workflow per run.

Hand-off contract (an internal design note): the API enqueues
`eap.agent_run` on the run queue with workflow_id = run_id and positional args
`(run_id, tenant_id, agent_id, version, spec_json, input_text)`. Those six arguments are frozen (DBOS stores them and
replays them into the next release) and are defined once, as `eap_schemas.agent_run.AgentRunArgs`: every start builds one
with keywords and passes `*args.positional()`. A new per-run option is a nullable `runs` column that `eap.start_run` reads
into `RunLink`, never a new argument.

Conversation turns (milestone 2) use exactly the same six arguments. Whether a run is a turn, and
which one, is carried in the run row (runs.conversation_id, runs.turn), which the API writes under
the conversation's lock before it enqueues. `eap.start_run` returns that link, so it is checkpointed
with the step; a workflow enqueued before conversations existed recorded `None` there and replays as
a standalone run. Keeping the arguments unchanged means an API and a worker of different releases
never disagree on the call shape, and workflows already queued or in flight recover unchanged.

Step layout of a run (each line is a DBOS step, so recovery replays recorded results):

    eap.start_run                       ensure the runs row, status -> running; returns the turn link,
                                        the stored request traceparent and the run options
    --- from here on, inside the `eap.run` span (child of the API request span) ---
    eap.append_event   start            run_started
    eap.load_history                    only for a conversation turn: the earlier COMPLETED turns'
                                        stored messages, passed to the agent as message_history
    eap-agent__dynamic_toolset__eap-spec-tools.get_tools
    eap-agent__model.request_stream     model request n (deltas NOTIFY'd live inside)
    eap.append_event   model:{n}:final  model_message (from the checkpointed response), with its
                                        usage and cost and, in the same transaction, its
                                        run_model_requests row (eap_worker.pricing); the row is
                                        usually written already by the model step itself (below)
    eap.append_event   tool:{id}:call   tool_call (before the tool runs)
    eap-agent__dynamic_toolset__eap-spec-tools.call_tool   tickets.create, MCP tools (mcp__<server>__<tool>),
                                        platform tools (retrieve)
    eap.append_event   tool:{id}:result tool_result
    ... (next model request) ...
    eap.append_event   end              run_completed | run_failed
    eap.finish_run                      status -> completed | failed | needs_attention

Durable events are written by our own steps from replayed data (never from inside the model
step), so a re-executed model request can never leave a stored message that differs from the
checkpointed one. Event keys are deterministic, and EventLog.append is idempotent per key.

Tracing: the API stores its request span's W3C traceparent on the run row. `eap.start_run` reads it
(so a replay uses the checkpointed value) and the rest of the run executes inside
`run_span(..., traceparent=...)`, so every later step, model request and tool call is in the API
request's trace. Spans are not durable state: a recovered run simply opens another `eap.run` span.
A checkpoint written before tracing existed (None, or no "traceparent" key) runs untraced.

Run options (milestone P0, P0.8 API / P0.11 worker): the effective model (`runs.model_id`, set when a
caller overrides the spec's model), the request context (`runs.request_context`) and whether the run
is a draft test run (`runs.draft_spec` set) also come back through `eap.start_run`'s recorded output,
so a replay uses the model and context of the first attempt even if the row changed since. A
checkpoint recorded before run options existed has no such keys and runs as before: the spec's model
and an empty context. The effective model is re-checked against the allowlist before the first model
request (and again by the resolver inside the model step). The request context is rendered into the
instructions (`eap_schemas.render_instructions`, `{{context.<name>}}`) and given to tools as the
read-only `RunDeps.request_context`; its values never go to spans or logs. A draft run is handed off
with version 0 and its snapshot as spec_json, so the spec it runs is fixed at enqueue time.

AG-UI client context (eap_worker.client_context): an AG-UI turn of a spec with
`accept_client_context` may carry free-form page data (`runs.client_context`), also returned by
`eap.start_run` (a key only such a run has, so no step layout or other output changes). It is put
before the turn's text in the user prompt, never in the instructions, and removed from the messages
the run stores; its values never go to events, spans or logs. A spec's input processors run on it
too, as one text, after the message's chain (not run at all when that one refused the turn) and
before `start`; their events and moderation usage keys end `:context`
(`processor:input:{i}:context`). A block or failure ends the run exactly like the message's. As for
the message (`runs.input`), the row keeps what the client sent, and the processed text is what the
step checkpoints, a replay and the model get.

Processors (milestone P0, P0.17; eap_worker.processors): only for a spec with processors, so a spec
without them keeps the exact step layout above. Input processors run on the turn's input after
`eap.start_run` and BEFORE `start` (their steps write no events), so run_started, the model, the
stored messages and the history all see the processed text; one `processor_result` event per
processor that ran (`processor:input:{i}`) follows `start`. Output processors run on every model
response that has text, after its model step and before its `model:{n}:final` event: the deterministic
ones on every such response, and all of them, moderation included, on the final answer (text and no
tool calls); events `processor:output:{i}:model:{n}`. A response without text (tool calls only, or an
empty or thinking-only answer the agent retries) is not checked. Thinking parts are dropped from
every stored response of such a spec (event and runs.messages). A moderation outcome's event
carries the moderation request's usage row (request key `moderation:input:{i}`, or
`moderation:output:{i}:model:{n}`). A block ends the run failed with `input_blocked` (no history load, no
model request) or `output_blocked` (the blocked response's model_message keeps only its usage and
`"blocked": true`, no text; nothing is stored as output or messages). Failed turns never enter a
later turn's history. A spec with output processors publishes no NOTIFY deltas.
Step and stream processors (parity round 2): `step_processors` wrap each tool call (eap_worker.step_processors,
events `processor:step:{i}:tool:{n}:args|result`); `stream_processors` filter live deltas in `_publish_deltas`
(nothing recorded there) and, with the output processors, run in the post-step output pass
(`processor:stream:{i}:model:{n}`), so the stored answer matches what was shown.

    eap.start_run
    eap.input_processors | eap-moderator__model.request ...   (input chain, list order)
    eap.input_processors | eap-moderator__model.request ...   (again on page context, when a turn has it)
    eap.append_event   start                   run_started (input = the processed text)
    eap.append_event   processor:input:{i}     processor_result, one per processor that ran
    ... (history, model request n) ...
    eap.output_processors | eap-moderator__model.request ...  (on the response's text)
    eap.append_event   processor:output:{i}:model:{n}   processor_result
    eap.append_event   model:{n}:final         model_message with the processed text

Retrieval (RAG and memory milestone, RM.11; eap_worker.platform_tools): a spec that attaches knowledge
bases gets the platform tool `retrieve` as the third member of its RunToolset. It adds NO step: its
knowledge base names are read inside the existing get_tools step, and the search (query embedding,
its `embedding` event and usage row under `embed:retrieve:{tool_call_id}`, then the SQL search)
runs inside the existing call_tool step, whose result is checkpointed. Its `tool_result` event also
carries the structured `sources`. A spec without knowledge bases keeps its exact toolset and steps.
Source numbers are unique across the run: each call continues from the sources the run's earlier
retrieve calls returned (eap_worker.platform_tools.retrieve_offset; the RetrieveNumbering capability
is a workflow-side hook around the call_tool step, so it adds no step either).

Working memory and history limits (RM.12; eap_worker.memory): only for a spec with `memory` AND a
conversation turn. `eap.start_run` also records the conversation's `resource_id` (None for a
standalone run; a checkpoint recorded before RM.12 has no such key). Such a turn does NOT run
`eap.load_history`; `eap.load_memory` takes its place in the sequence, after the model and tool
checks (so a failure there ends the run with a durable run_failed) and never for a blocked input:

    eap.start_run
    ... input processors, `start`, processor events ...
    eap.load_memory                     snapshot: resource_id, working memory note, history after
                                        memory.history (last_turns, max_tokens), then the byte cap
    eap-agent__dynamic_toolset__eap-spec-tools.get_tools   (+ update_working_memory when writable)
    ...
    eap-agent__dynamic_toolset__eap-spec-tools.call_tool   update_working_memory: its write, the
                                        `memory_updated` event (`memory:wm:{tool_call_id}`) and the
                                        ledger row in one transaction

The recorded note is rendered into the instructions as a delimited "Working memory" block, fixed
for the turn. It is never stored: runs.messages keep the base instructions only, and
update_working_memory's arguments are a placeholder there and in the model_message and tool_call
events (eap_worker.memory.scrub_memory_messages; history re-renders the block from eap.load_memory). A spec without `memory`, a standalone run and a workflow child run keep their exact
step layout, toolset and full history (up to EAP_MAX_HISTORY_BYTES).

Observational memory (RM.13; eap_worker.observational): only for a spec with `memory.observational`
AND a conversation turn that completed. eap.load_memory then also reads the active observations
(the history starts after the turns they cover) and the instructions get an "Earlier in this
conversation" block (never stored). After `eap.finish_run`, so the answer is never delayed and the
run's status is already `completed`:

    eap.finish_run
    <enqueue eap.memory_observe_run>    child workflow `{run_id}:memory-observe` on the partitioned
                                        queue `eap-memory-observe` (key: conversation id, one
                                        running per conversation), then DBOS.getResult; its steps:
    eap.memory_observe                  snapshot; decides observe / reflect / nothing (no write)
    eap-observer__model.request         only to observe: the observer request (model per call,
                                        allowlist checked inside the step)
    eap.memory_observe_write            the observation, its `memory_updated` event and usage row
                                        (`memory:observe:{turn}`) in one transaction, or one
                                        `memory_observe_failed` event
    eap-observer__model.request         only to reflect
    eap.memory_reflect                  the reflection (`memory:reflect:{turn}`), or the failure event

A failure there never changes the run's status. Without `memory.observational` the layout is the
RM.12 one exactly (no post-turn step).

Semantic recall (RM.14; eap_worker.recall): only for a spec with `memory.semantic_recall` AND a
conversation turn. Pre-turn, right after eap.load_memory (so never for a blocked input), one step
embeds the processed input, searches, widens the hits and checkpoints the groups, which the
instructions show as a "Related earlier conversations" block (never stored); post-turn, for a
completed turn, one step indexes the processed input and the final answer:

    eap.load_memory
    eap.memory_recall                   query embedding (`embed:recall:{turn}`), search excluding the
                                        turns in context, neighbours, the 8 KiB fit; its `embedding`
                                        event and usage row
    ... the turn ...
    eap.finish_run
    eap.memory_index                    redact, embed (`embed:index:{turn}`), MemoryStore.index_turn
                                        with its `embedding` event and usage row in one transaction
    eap.memory_observe_run ...          (RM.13, when configured: the observer child workflow)

A recall or index failure (embedding model no longer allowed, provider error, redaction) is one
text-free `embedding` event `embed:{recall|index}:{turn}:failed` and never fails the turn. Without
`memory.semantic_recall` the layout is the RM.12 / RM.13 one exactly.

Structured output (agent capabilities milestone, AC.4; eap_worker.capabilities): only for a spec with
`output`. `_drive_agent` passes a per-run `output_type` (`final_result` tool, native or prompted
`StructuredDict`) and `retries={"output": max_retries}`; the construction-time SpecCapability checks
every candidate against the JSON Schema workflow-side (no step) and asks the model again with
value-free errors. A spec without `output` passes neither and keeps its exact step layout. Inside
`_drive_agent` only:

    eap-agent__model.request_stream     the candidate (no live deltas for a structured spec)
    eap.output_processors_structured    only with output processors: string leaves of the candidate
    eap.append_event   processor:output:{i}:model:{n}
    eap.append_event   model:{n}:final  model_message with "output_candidate": true
    eap-agent__event_stream_handler     (tool mode) the output tool's call and result events
    eap.append_event   output:{n}:retry output_retry {model_request, errors: [json paths], cause},
                                        per rejected candidate (no `tool:{id}` events for final_result)
    ... (next model request) ...
    eap.output_processors_structured | eap-moderator__model.request   only with output processors:
                                        the final pass over the validated object (list order;
                                        moderation once, on its canonical JSON), then re-validation
    eap.append_event   processor:output:{i}:final   (moderation outcomes, or a block)
    eap.append_event   end              run_completed {output: canonical JSON, output_json: object}
    eap.finish_run                      runs.output = canonical JSON, runs.output_format = json

Retries exhausted end the run `output_invalid`; native mode on a model without JSON-schema output
ends it `output_mode_unsupported`; a processed object that breaks the schema ends it
`output_blocked` with reason `schema_invalid_after_processing`. Memory consumes the canonical JSON
text (eap.memory_index) and the observer renders the object as the answer (observational.turn_text).

Limits and fallback (AC.5): only for a spec with `limits` or `fallback_models`. Native limits
(`max_requests`, `max_tool_calls`, token caps) go to the run as `usage_limits` (no argument without
them, so Pydantic AI's default of 50 requests stays); a breach ends the run `usage_limit_exceeded`
with `{limit, value}`. `limits.max_cost_usd` adds one step before every model request n >= 1:

    eap.check_budget                    SUM(cost_usd) of the run's recorded run_model_requests rows
                                        (unpriced = 0); at or over the cap: run_budget_exceeded
    eap-agent__model.request_stream     model request n

Fallback adds no step: the resolver builds a FallbackModel inside the model step (every request
starts at the primary). The fallback models are re-checked against the allowlist at run start. A
per-run model override disables fallback (`run_started.fallback: "disabled_by_override"`). The
`model_message` event of EVERY model request carries `answering_model` (the `provider:name` id of
the model that answered: the run's model without a chain); a request on a chain also adds
`requested_model_id`, `fallback_index` and
`failed_attempts: [{model_id, outcome, error_type}]`; its usage row is the ANSWERING model's, and
failed attempts that reported usage get rows `model:{n}:failed:{k}` in the same transaction. Every
model failing ends the run `fallback_exhausted` (`cause`: the first failure's code; AC.17 adds
`model_request` and `failed_attempts: [{model_id, outcome, error_type, http_status?, timestamp?,
duration_ms?}]`, no text, built in workflow code from the recorded exception: no new step). A failed
attempt's error text is reduced to its type and HTTP status (pricing.safe_attempt_error) in every
event and in runs.messages; spans keep only the type (instrumentation without content, plus the
redacting exporter). The one place it stays verbatim is the model step's own DBOS checkpoint in
the system database (the recorded ModelResponse, like the model's output itself), which is
operator-only and never served to tenants. Token caps (`max_input_tokens`, `max_output_tokens`,
`max_total_tokens`) are checked by the workflow on each response against the run's RECORDED token
counts (the usage rows: the streamed usage guard's corrected count, failed fallback attempts with
usage included; RecordedTokens), not the provider's raw RunUsage, before its output processors run
(so a response over a cap never triggers a billed moderation request); the run fails right after
the response's model_message event and usage row are written (so a billed request is never lost)
and before its tools run. With output processors that event carries no text (`"withheld":
"usage_limit_exceeded"`), since the processors never checked it.

Billed usage is recorded inside the model step (loops D12, LP.8): a cancel fences the next DBOS
operation, so the `model:{n}:final` append of a request that finished after a cancel never runs.
DBOSDurability resolves the run's model inside the model-request step, so the agent's
ResolveModelId resolver wraps every resolved model in UsageRecordingModel (_recording_resolver).
When the wrapped request returns, or its stream is drained and closed, still inside the step, it
prices the response exactly as the workflow does (_request_usage) and writes its
`run_model_requests` rows (`model:{n}`, plus `model:{n}:failed:{k}`) with ON CONFLICT DO NOTHING;
the later append writes the same keys and so skips them. The event stream handler
(_publish_deltas) only publishes deltas and writes nothing. No step is added; a failed write is
logged and left to the append, so it never retries (re-bills) the model call.
- A crash after that write and before the step's checkpoint re-executes the request (billed again,
  as before this change). The first execution's row stands (first write wins), and the
  `model:{n}:final` event takes its usage, model and cost fields from that stored row
  (append_event_step), so the event and run_model_requests always agree; the event's message,
  text and fallback fields describe the checkpointed (second) response. The second execution's
  cost is not recorded: before this change the first one's was lost instead.
- Suspended responses (Pydantic AI's background/batch `state == "suspended"`) are not recorded in
  the step: their usage is provisional. Forward risk, if such a model is ever used: the completing
  request must record the real usage under `model:{n}`, which the append does today; recording the
  provisional one first would make the real one a no-op (first write wins).

Tool approval (AC.6; eap_worker.capabilities): only for a spec with `approvals`, and only when the
model calls a gated tool. SpecCapability marks the gated tools `unapproved`; Pydantic AI first runs the
response's ungated tool calls as usual, then collects the gated ones, and the capability waits
durably INSIDE `_drive_agent` (after the response's `model:{n}:final` and `tool:{id}:call` events
and its ungated calls; before any gated call runs):

    eap-agent__event_stream_handler     the gated call's FunctionToolCallEvent and the deferred batch
    eap.tool_approval_begin             per gated call: deadline, `tool_approval_waiting`
                                        (`tool:{id}:approval:waiting`) and its inbox row
    eap.tool_approval_decisions         \
    eap.workflow_clock                   } the batch loop, until all are decided or the deadline
    DBOS.recv                           /  (then `tool_approval_timed_out` per undecided call)
    eap-agent__event_stream_handler     the deferred results
    eap-agent__dynamic_toolset__eap-spec-tools.call_tool   an approved call, as usual
    eap.append_event   tool:{id}:result tool_result; `status: "denied"` and the denial text for a
                                        denied or timed-out call (which never reaches the toolset)

`eap.start_run` records `approval_mode` (`deny` for a child of an `eval` run, else `interactive`;
absent in an older checkpoint: interactive) and `approval_timing` (hour and poll seconds). In deny
mode a gated call is denied at once (`eap.tool_approval_deny`, no wait, no inbox row). The run stays
`running` (display `waiting_approval`) and keeps heartbeating; no post-turn step runs before the
wait resolves. A spec without `approvals` has no such step.

Client (frontend) tools (AG-UI milestone, AGUI.7; eap_worker.client_tools): only for an AG-UI turn
that declares them (`runs.client_tools`, recorded by eap.start_run), or the turn after one that ended
on them. They add NO step. The declared tools join RunToolset as `external` tools (listed inside the
existing get_tools step) and the run's output type gains DeferredToolRequests; their arguments are
checked workflow-side (ClientToolsCapability). A model call of one writes its `tool:{id}:call` event
and then ENDS the turn: `run_completed {output: null, pending_tool_call_ids}`, status completed, no
output, no post-turn memory step. The next turn's eap.start_run records those pending calls and its
`client_tool_results`; before its first model request it writes one `tool:{id}:result` event
(`source: "client"`) per pending call (the client's content or error, else "not executed by the
client") and continues the pending response with DeferredToolResults:

    eap.start_run                       ... + client_tools, client_tool_results, client_tool_pending
    eap.append_event   start
    eap.load_history | eap.load_memory ...
    eap.append_event   tool:{id}:result tool_result {source: "client"}, per pending call
    eap-agent__dynamic_toolset__eap-spec-tools.get_tools
    eap-agent__model.request_stream     ...

A spec or turn without client tools (and without a pending previous turn) keeps its exact layout.

The end of the post-turn steps (P1.C1; eap_worker.post_turn): for a spec with `semantic_recall`
and/or `observational` and a completed conversation turn, after the steps above (index first, then
the observer workflow and its getResult), ONE more event:

    eap.append_event   memory:post_turn:{turn}   post_turn_done {observe: created|skipped|failed|off,
                                                 index: done|skipped|failed|off}; no text

It is appended after the last existing post-turn step (recorded prefixes still match; the deploy
still drains in-flight runs as a precaution). A spec without either feature keeps its exact layout.

Failures: exception text never leaves the worker. `eap_worker.errors.classify` turns the exception
into a stable code and a fixed user-safe message (stored as runs.error and in run_failed); logs and
the run span get only the code, the exception type and the run/tenant ids.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
import logging
from decimal import Decimal
from functools import partial
from typing import Any, TypedDict
from uuid import UUID, uuid4

from dbos import DBOS
from pydantic_ai import Agent, RunContext
from pydantic_ai.models import Model, ModelRequestParameters, StreamedResponse, infer_model
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.capabilities import ResolveModelId
from pydantic_ai.durable_exec.dbos import DBOSDurability
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    RetryFeedbackPart,
    RetryPromptPart,
    TextPart,
    TextPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.messages import repair_messages
from pydantic_ai.settings import ModelSettings
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.usage import UsageLimits
from pydantic_ai.toolsets import AbstractToolset, DynamicToolset, FunctionToolset
from pydantic_core import to_jsonable_python

from eap_observability import log_context, log_failure, run_span, set_run_outcome
from eap_runtime import RunDeps, SideEffectOutcomeUnknown, ToolNotAllowedError, check_spec_tools, toolset_for_spec
from eap_run_store import ENQUEUE_FAILED_ERROR, AgentMessageStore, AgUiStore, ConversationNotFound, KnowledgeStore, MemoryEvent, MemoryStore, ScorerStore
from eap_schemas import settings as platform_settings
from eap_schemas import AgentSpec, approval_required_tool_names
from eap_schemas import ModelSettings as ModelSettingsSpec
from eap_schemas.approvals import refused_tool_error
from eap_schemas.architect import ARCHITECT_READ_TOOL_IDS
from eap_schemas.run_options import RunOptions
from eap_schemas.tools import ungated_always_gated_tools
from eap_worker.db_retry import DB_STEP_RETRY
from eap_worker.guarded_call import guarded_toolset
from eap_worker.grants import ensure_grant_set
from eap_schemas.limits import RunBudgetExceeded, UsageLimitsSpec
from eap_schemas.output import OUTPUT_TOOL_NAME, OutputInvalid
from eap_schemas.tools import RETRIEVE_TOOL_NAME
from eap_schemas.client_context import client_context_text, render_client_context
from eap_schemas.request_context import RequestContextError, render_instructions, validate_request_context
from eap_worker.capabilities import (
    LOOP_BODY_DENY_REASON,
    ApprovalSettings,
    SpecCapability,
    error_paths,
    output_type_for,
    read_approval_timing,
    reset_approval_settings,
    retries_for,
    set_approval_settings,
    schema_errors,
)
from eap_worker.client_tools import (
    ClientResume,
    ClientToolArgsInvalid,
    ClientToolsCapability,
    ClientToolsRun,
    client_resume,
    client_tools_from_link,
    MAX_CHAIN_CHARS,
    MAX_CHAIN_TURNS,
    NOT_CONTINUED_MESSAGE,
    CLIENT_SOURCE,
    chain_link_size,
    clip_chain_text,
    check_client_tool_calls,
    client_args_valid,
    client_toolset_for_run,
    dangling_tail,
    logical_turn_texts,
    pending_ids,
    pending_link,
    reset_client_tools,
    resumable,
    retries_exhausted,
    set_client_tools,
)
from eap_worker.config import WORKFLOW_NAME
from eap_worker.crash import crash_gate, crash_point
from eap_worker.errors import (
    SCHEMA_INVALID_AFTER_PROCESSING,
    describe_fallback_exhausted,
    describe_usage_limit,
    token_limit_breach,
    InputBlocked,
    OutputBlocked,
    OutputModeUnsupported,
    RequestContextInvalid,
    classify,
    is_model_timeout,
    native_output_unsupported,
)
from eap_worker.mcp import RunToolset, mcp_toolset_for_run
from eap_worker.memory import (
    instructions_with_memory,
    load_memory_step,
    memory_context,
    memory_of,
    scrub_memory_message,
    scrub_memory_messages,
    scrub_memory_tool_args,
    with_memory,
)
from eap_worker.observational import observe_after_turn
from eap_worker.post_turn import finish_post_turn, has_post_turn_steps
from eap_worker.scoring import is_judge, score_run_step, start_live_judges
from eap_worker.spans_step import record_spans
from eap_worker.read_only import READ_ONLY_NOTE, is_read_only, run_is_read_only
from eap_worker.recall import index_after_turn, recall_before_turn
from eap_worker.step_processors import StepProcessorCapability
from eap_worker.agent_messages import AgentQuestionsCapability, deliver_inbox
from eap_worker.agent_tools import AgentToolsCapability, agent_toolset_for_run
from eap_worker.workflow_tools import WorkflowToolsCapability, workflow_toolset_for_run
from eap_worker.control_bridge import control_toolset_for_run
from eap_worker.operations_tools import operations_toolset_for_run
from eap_worker.workflow_management import ArchitectHandoffCapability, management_toolset_for_run
from eap_worker.platform_tools import (
    RetrieveNumbering,
    check_no_hidden_tools,
    platform_toolset_for_run,
    strip_knowledge_images,
)
from eap_worker import shared_memory
from eap_worker.models import PLACEHOLDER_MODEL, fallback_chain, make_resolver, model_id_for
from eap_worker.pricing import (
    USAGE_OUTPUT_BELOW_REASONING,
    failed_attempt_rows,
    fallback_usage,
    request_usage_input,
    scrub_failed_attempts,
    scrub_failed_attempts_message,
    usage_record,
)
from eap_processors import compiled_chain
from eap_worker.processors import (
    ChainRun,
    describe,
    processed_message,
    processed_messages,
    processed_output_call,
    replace_responses,
    run_chain,
    run_structured_chain,
    scrub_retry_inputs,
    strip_thinking,
)
from eap_worker.client_context import CONTEXT_KEY_SUFFIX, strip_client_context, with_client_context
from eap_worker.runtime import WorkerDeps, declared_context, get_runtime
from eap_worker.supervision_facts import (
    instructions_with_supervision_facts,
    strip_supervision_facts_messages,
    wants as wants_supervision_facts,
)
from eap_worker.system_context import (
    EVENT_KEY as SYSTEM_CONTEXT_EVENT_KEY,
    EVENT_TYPE as SYSTEM_CONTEXT_EVENT_TYPE,
    instructions_with_system_context,
    load_system_context_step,
    strip_system_context_messages,
    wants_system_context,
    with_system_context,
)
from eap_worker.workflow_eval import canonical_json, non_finite_path

log = logging.getLogger("eap_worker")

AGENT_NAME = "eap-agent"
TOOLSET_ID = "eap-spec-tools"
HEARTBEAT_SECONDS = 5.0


# --------------------------------------------------------------------------- agent (one, generic)


def _instructions(ctx: RunContext[WorkerDeps]) -> str:
    # Rendered workflow-side from the recorded context (and, for a memory turn, the recorded
    # eap.load_memory output), so every (re)execution sends the same text.
    spec = ctx.deps.spec
    if not spec.context_fields:
        base = spec.instructions
    else:
        base = render_instructions(spec.instructions, ctx.deps.request_context, spec.context_fields)
    memory = memory_of(ctx.deps)
    text = base if memory is None else instructions_with_memory(base, memory)
    # The built-in Architect's recorded platform-facts block (eap_worker.system_context); other runs have none.
    text = instructions_with_system_context(text, ctx.deps)
    # Any agent with `workflows.manage` gets the platform's fixed supervision-facts block (pure, nothing recorded).
    text = instructions_with_supervision_facts(text, spec)
    return f"{text}\n\n{READ_ONLY_NOTE}" if is_read_only(ctx.deps) else text


def _knowledge_store() -> KnowledgeStore:
    """The worker's KnowledgeStore (cheap: a sessionmaker on the runtime's engine)."""
    return KnowledgeStore(get_runtime().engine)


def _memory_store() -> MemoryStore:
    """The worker's MemoryStore (cheap: a sessionmaker on the runtime's engine)."""
    return MemoryStore(get_runtime().engine)


async def _toolset_for_run(ctx: RunContext[WorkerDeps]) -> AbstractToolset[Any]:
    """Only the published spec's tools: built-ins checked against registry + allowlist, plus its MCP
    tools (eap_worker.mcp), plus the platform tools it uses (eap_worker.platform_tools: `retrieve`
    when it attaches knowledge bases, `update_working_memory` for a memory turn with writable
    working memory), plus an AG-UI turn's client tools (eap_worker.client_tools). No I/O here: MCP server rows and secrets, and knowledge base
    names, are read later, inside the get_tools step (and MCP secrets inside a newly reserved call),
    so a replayed step needs neither the database nor the platform key. A spec without MCP tools and
    platform tools gets exactly the FunctionToolset it always did."""
    rt = get_runtime()
    spec = ctx.deps.spec
    check_no_hidden_tools(spec)
    read_only = is_read_only(ctx.deps)
    if read_only:
        # Read tools only (eap_worker.read_only): an allowlist over the spec, no MCP server, client tool, agent or workflow.
        spec = spec.model_copy(update={
            "tools": tuple(t for t in spec.tools if t in ARCHITECT_READ_TOOL_IDS), "mcp_tools": (), "agent_tools": (),
            "workflow_tools": (),
        })
    builtin: FunctionToolset[RunDeps] = toolset_for_spec(spec, rt.registry, ctx.deps.allowed_tools)
    if spec.tools:  # every call goes through the guard inside its call step (eap_worker.guarded_call)
        builtin = guarded_toolset(builtin, rt.registry, rt.engine)
    mcp = mcp_toolset_for_run(rt.engine, ctx.deps.tenant_id, spec.mcp_tools) if spec.mcp_tools else None
    platform = platform_toolset_for_run(ctx.deps, knowledge=_knowledge_store, memory=_memory_store)
    # AGUI.7: an AG-UI turn's client tools (`external`: never called here), from the run's recorded
    # declarations (set by _drive_agent); None for every other run.
    client = None if read_only else client_toolset_for_run()
    # The Architect's bridge to the MCP control plane (`control__*`): only a spec that lists
    # `platform.list_capabilities`, which only a built-in agent may (eap_worker.control_bridge).
    control = control_toolset_for_run(spec)
    # Agents as tools: other published agents the model may call as child runs (eap_worker.agent_tools).
    agents = agent_toolset_for_run(spec)
    # Workflows as tools: published workflows the model may call as child runs (eap_worker.workflow_tools).
    workflows = workflow_toolset_for_run(spec)
    # Workflow management (`workflows.manage`): the `workflows__*` tools over the API, as the run's principal.
    management = management_toolset_for_run(spec)
    # Operations as cards (`operations.propose`): `operations__find` over the API; `operations__propose` is a registry tool.
    operations = operations_toolset_for_run(spec)
    if all(t is None for t in (mcp, platform, client, control, agents, workflows, management, operations)):
        return builtin
    return RunToolset(builtin, mcp, platform, client, control, agents, workflows, management, operations)


def _text_of(event: Any) -> str | None:
    if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
        return event.part.content or None
    if isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
        return event.delta.content_delta or None
    return None


def _request_usage(
    model_chain: tuple[str, ...] | list[str], model_id: str, response: ModelResponse
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A model response's usage input for `eap.append_event` (`failed` rows included) and its
    fallback fields (`answering_model` always; the fallback fields too with a chain): the one
    computation the workflow's model_message append and the model step's usage write share, so
    their rows agree. Both pass the response as `streamed_response`, so the streamed usage guard
    (request_usage_input) corrects the same usage in both places."""
    fallback_data: dict[str, Any] = {}
    if len(model_chain) > 1:
        # AC.5: priced as the model that answered; failed attempts with usage get rows.
        # Streamed (model.request_stream): the answering model's impossible usage is corrected by
        # the guard (request_usage_input).
        usage, fallback_data, failed_usage = fallback_usage(model_chain, response, streamed_response=response)
        if failed_usage:
            usage["failed"] = failed_usage
    else:
        # Streamed (model.request_stream): a gateway's impossible usage is corrected here.
        usage = request_usage_input(model_id, response.model_name, response.usage, streamed_response=response)
        fallback_data = {"answering_model": model_id}  # AC.5: on every model_message
    return usage, fallback_data


def _usage_rows(request_key: str, usage: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The run_model_requests rows of one model request (its own, then its failed attempts') and
    the fields its event gets (usage_record)."""
    row, fields = usage_record(request_key, usage)
    failed = usage.get("failed") or []
    return [row, *failed_attempt_rows(request_key, failed, row["created_at"])], fields


# The model request in progress of this workflow execution (set by _drive_agent; read inside the
# model step, in the same task, by UsageRecordingModel): run, tenant, the model chain and the
# request's index n.
_MODEL_REQUEST: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "eap_model_request", default=None
)


# Set while the model step prices its response (_record_usage_in_model_step): the workflow prices
# the same response again for its model_message event, and that one logs the usage guard's
# `usage_output_below_reasoning` warning, so the step's computation stays quiet (one warning per
# request, as before).
_QUIET_USAGE_GUARD: contextvars.ContextVar[bool] = contextvars.ContextVar("eap_quiet_usage_guard", default=False)


class _QuietUsageGuardFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not (_QUIET_USAGE_GUARD.get() and getattr(record, "code", None) == USAGE_OUTPUT_BELOW_REASONING)


logging.getLogger("eap_worker").addFilter(_QuietUsageGuardFilter())


def _write_request_usage(tenant_id: str, run_id: str, rows: list[dict[str, Any]]) -> None:
    """Insert a model request's usage rows under the run-row lock (the lock event appends take),
    first write wins per request key. An unknown run writes nothing."""
    from sqlalchemy import text as sql_text
    from sqlalchemy.orm import Session

    from eap_run_store import insert_usage_in_session

    with Session(get_runtime().engine) as session:
        owned = session.execute(
            sql_text("SELECT id FROM runs WHERE id = :r AND tenant_id = :t FOR UPDATE"),
            {"r": run_id, "t": tenant_id},
        ).fetchone()
        if owned is None:
            session.rollback()
            return
        insert_usage_in_session(session, tenant_id, run_id, rows)  # together: see its docstring
        session.commit()


_USAGE_COLUMNS = (
    "model_id", "provider_model_name", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens", "usage_measured", "cost_usd", "price_source",
)


def _stored_usage_row(tenant_id: str, run_id: str, request_key: str) -> dict[str, Any] | None:
    """The run's recorded run_model_requests row for `request_key` (the _USAGE_COLUMNS), or None."""
    from sqlalchemy import text as sql_text

    with get_runtime().engine.connect() as conn:
        row = conn.execute(
            sql_text(
                f"SELECT {', '.join(_USAGE_COLUMNS)} FROM run_model_requests"
                " WHERE tenant_id = :t AND run_id = :r AND request_key = :k"
            ),
            {"t": tenant_id, "r": run_id, "k": request_key},
        ).mappings().first()
    return dict(row) if row is not None else None


def _same_usage(stored: dict[str, Any], row: dict[str, Any]) -> bool:
    """Whether a stored row records the same request as `row` (cost and price source aside, which
    depend only on these and the price file)."""
    return all(stored[c] == row[c] for c in _USAGE_COLUMNS if c not in ("cost_usd", "price_source"))


def _usage_fields_from_row(stored: dict[str, Any]) -> dict[str, Any]:
    """A model_message event's usage fields (pricing.usage_record's shape) from a stored row, marked
    `recorded_attempt: "earlier"`: the row of an earlier execution of the model step."""
    cost = stored["cost_usd"]
    return {
        "model_id": stored["model_id"],
        "usage": {
            "input_tokens": stored["input_tokens"],
            "output_tokens": stored["output_tokens"],
            "cache_read_tokens": stored["cache_read_tokens"],
            "cache_write_tokens": stored["cache_write_tokens"],
            "measured": stored["usage_measured"],
            "provider_model_name": stored["provider_model_name"],
            "price_source": stored["price_source"],
            "recorded_attempt": "earlier",
        },
        "cost_usd": None if cost is None else format(cost, "f"),
    }


async def _record_usage_in_model_step(response: ModelResponse) -> None:
    """Inside the model-request step, once the response is complete: write its usage rows (module
    docstring, "Billed usage is recorded inside the model step"). Only for the run's own requests
    (_drive_agent sets _MODEL_REQUEST); never raises."""
    current = _MODEL_REQUEST.get()
    if current is None or getattr(response, "state", "complete") == "suspended":
        return  # not the run's own request, or provisional usage (module docstring)
    try:
        quiet = _QUIET_USAGE_GUARD.set(True)
        try:
            usage, _fallback = _request_usage(current["model_chain"], current["model_id"], response)
        finally:
            _QUIET_USAGE_GUARD.reset(quiet)
        rows, _fields = _usage_rows(f"model:{current['n']}", usage)
        await asyncio.to_thread(_write_request_usage, current["tenant_id"], current["run_id"], rows)
    except Exception as exc:  # noqa: BLE001 - the model_message append writes the same rows
        log_failure(
            log, "usage not recorded in the model step", exc, code="usage_in_step_failed",
            level=logging.WARNING, run_id=current["run_id"], tenant_id=current["tenant_id"],
        )


class UsageRecordingModel(WrapperModel):
    """The run's resolved model (eap_worker.models' resolver, a FallbackModel included), wrapped so
    that the request's usage is recorded inside the durable model step (DBOSDurability resolves
    the model inside that step): after a streamed response is complete, or a request returns.
    Requests behave exactly as the wrapped model's."""

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        response = await self.wrapped.request(messages, model_settings, model_request_parameters)
        await _record_usage_in_model_step(response)
        return response

    @asynccontextmanager
    async def request_stream(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
        run_context: RunContext[Any] | None = None,
    ) -> AsyncIterator[StreamedResponse]:
        async with self.wrapped.request_stream(
            messages, model_settings, model_request_parameters, run_context
        ) as streamed:
            yield streamed
        # The consumer drained and closed the stream: the request is complete (and billed).
        await _record_usage_in_model_step(streamed.get())


def _recording_resolver(resolver: Any) -> Any:
    """The ResolveModelId callback, with every resolved model wrapped in UsageRecordingModel (a
    model id the resolver leaves to Pydantic AI is inferred here, as Pydantic AI would)."""

    def resolve(ctx: Any, model_id: str) -> Model:
        model = resolver(ctx, model_id)
        return UsageRecordingModel(model if model is not None else infer_model(model_id))

    return resolve


async def _publish_deltas(ctx: RunContext[WorkerDeps], events: Any) -> None:
    """DBOSDurability event_stream_handler.

    Model events arrive here live, inside the model-request step; each execution of that step
    (first try, DBOS retry, or re-execution after a crash) gets a fresh `attempt` uuid so the UI can
    drop partial text from an abandoned attempt. Deltas go out over NOTIFY and are never stored.
    Workflow-side events (tool calls/results) also reach this handler, in their own steps; they
    carry no text and are ignored here, because durable events are written by `eap.append_event`.
    """
    attempt = str(uuid4())
    model_request = ctx.run_step - 1  # run_step is 1 for the first model request of a run
    run_id = str(ctx.deps.run_id)
    rt = get_runtime()
    # Output processors (P0.17): unchecked text must never reach the client, so no live deltas; the
    # UI waits for the checked model_message. Structured output (AC.4): no deltas either (native and
    # prompted modes would stream raw JSON fragments). The crash point stays where the delta would go.
    live = not ctx.deps.spec.output_processors and ctx.deps.spec.output is None
    # Stream processors (parity round 2): a live filter on each delta. Nothing is recorded here (this
    # runs inside the model-request step): the post-step output pass runs the same processors on the
    # whole response and writes the events, so the stored answer agrees with what was shown. A
    # modified delta is published modified; a block stops publishing for the rest of this response.
    # A pattern split across two deltas is only caught by that post-step pass.
    stream_chain = None
    passed: dict[int, int] = {}  # max_length processors: characters let through so far (whole response)
    if live and ctx.deps.spec.stream_processors:
        try:
            stream_chain = compiled_chain(ctx.deps.spec.stream_processors, "stream_processors")
        except Exception:  # noqa: BLE001 - fail closed: no unfiltered text goes out
            live = False
    async for event in events:
        text = _text_of(event)
        if text:
            await asyncio.to_thread(crash_gate, "model_request")  # crash tests only (EAP_CRASH_GATE_FILE)
            if live and stream_chain is not None:
                try:
                    text = await asyncio.to_thread(_filter_delta, stream_chain, text, passed)
                except Exception:  # noqa: BLE001 - never publish what the chain could not check
                    text = None
                if text is None:  # blocked: the client sees the stream end early
                    live = False
            if live and text:
                await asyncio.to_thread(rt.publish_delta, run_id, model_request, attempt, text)
            crash_point("model_request")


def _filter_delta(chain: Any, text: str, passed: dict[int, int]) -> str | None:
    """One live delta through the stream chain; None when a processor blocks. `max_length` counts
    characters across the deltas of the response (`passed`), so the live text is capped exactly where
    the post-step pass caps the whole answer; the other processors act per delta."""
    from eap_processors.engine import MaxLength, new_budget

    budget = new_budget()
    for i, processor in enumerate(chain):
        if isinstance(processor, MaxLength):
            seen = passed.get(i, 0)
            limit = processor.config.max_chars
            if seen + len(text) > limit:
                if processor.config.action == "block":
                    return None
                text = text[: max(limit - seen, 0)]
            passed[i] = seen + len(text)
            continue
        result = processor.apply(text, budget)
        if result.blocked:
            return None
        text = result.text
    return text


agent: Agent[WorkerDeps, str] = Agent(
    PLACEHOLDER_MODEL,  # placeholder; each run passes model=<spec model id>, resolved inside the model step
    name=AGENT_NAME,
    deps_type=WorkerDeps,
    instructions=_instructions,
    toolsets=[DynamicToolset(_toolset_for_run, id=TOOLSET_ID)],
    model_settings=ModelSettings(max_retries=0),
    capabilities=[
        # AC.5: the spec's fallback chain for requests to its primary model (eap_worker.models).
        # Wrapped (LP.8): the request's usage row is written inside the model step itself.
        ResolveModelId(_recording_resolver(make_resolver(lambda: get_runtime().settings, fallback=True))),
        # Run-wide source numbers for retrieve (a workflow-side hook around the call_tool step: no step).
        RetrieveNumbering(),
        # Step processors (parity round 2): arguments and results of each tool call; a no-op without
        # `step_processors` (workflow-side hook, steps only for specs that list them).
        StepProcessorCapability(),
        # The run spec's behaviour (eap_worker.capabilities; AC.4: the output schema check). Workflow-side
        # hooks only: no step. Before DBOSDurability, which stays last.
        SpecCapability(),
        # AGUI.7: the schema check of client tool arguments (workflow-side, no step; a no-op without
        # client tools).
        ClientToolsCapability(),
        # Agents as tools: an agent-tool call is a child agent run started and awaited workflow-side
        # (a pass-through for every other tool; steps only for a spec with `agent_tools`).
        AgentToolsCapability(),
        ArchitectHandoffCapability(),
        # Workflows as tools: a workflow-tool call is a child workflow run started and awaited workflow-side
        # (a pass-through for every other tool; steps only for a spec with `workflow_tools`).
        WorkflowToolsCapability(),
        # Agent messages: `ask_parent` waits workflow-side, and a `reply_to_child` wakes the asking run (a
        # pass-through for every other tool).
        AgentQuestionsCapability(),
        DBOSDurability(
            parallel_execution_mode="sequential",
            event_stream_handler=_publish_deltas,
            # A request that ran out of time is not retried: the turn fails at once, not after a second full wait.
            model_step_config={
                "retries_allowed": True, "max_attempts": 2, "interval_seconds": 1.0, "backoff_rate": 2.0,
                "should_retry": lambda exc: not is_model_timeout(exc),  # type: ignore[typeddict-unknown-key]
            },
            # Tool calls (dynamic toolset steps): no automatic retry; idempotency comes from side_effects.
            mcp_step_config={"retries_allowed": False},
            event_stream_handler_step_config={"retries_allowed": False},
        ),
    ],
)


# --------------------------------------------------------------------------- steps (business writes)


DRAFT_VERSION = 0  # the hand-off `version` of a draft test run (published versions start at 1)
# run_started's `input` when the input processors blocked the input (or failed): never the raw text.
WITHHELD_INPUT = "[withheld: blocked by the agent's input processors]"


class RunLink(TypedDict, total=False):
    """What `eap.start_run` returns, recorded with the step (a DBOS checkpoint). Every key is optional in the type
    because a checkpoint recorded before a key existed lacks it: read such a key with `.get(...)`, and never rename or
    drop one. A new per-run option is a `RunOptions` field (eap_schemas.run_options) over a nullable `runs` column that
    `start_run_step` copies in here; it is never a new argument of `agent_run` (apps/worker/README.md, "Changing a
    workflow")."""

    conversation_id: Any  # the run's conversation, None for a standalone run
    turn: int | None  # the turn number within the conversation, None for a standalone run
    resource_id: str | None  # RM.12: the conversation's resource_id, read only for a spec with `memory`, else None;
    # informational: eap.load_memory's snapshot is authoritative for the working memory key, and RM.14's recall store
    # calls read the resource from the conversation row themselves
    traceparent: str | None  # the API request's W3C traceparent, None when the API had telemetry off
    superseded: bool  # True when this turn must not run (see mark_running); a replay takes the same branch
    model_id: str | None  # the run's effective model; None: the spec's
    request_context: dict[str, Any]  # the run's validated context, {} when none
    client_context: dict[str, Any]  # AG-UI turn's free-form client context (eap_worker.client_context); only present when set
    model_settings: dict[str, Any]  # the run's model setting overrides, {} when none
    is_draft: bool  # whether it is a draft test run
    approval_mode: str  # AC.6: "deny" for a child run of an `eval` run and for an agent step in a workflow loop body, else "interactive"
    approval_timing: Any  # the approval knobs (capabilities.read_approval_timing), recorded so a replay waits and denies as the first attempt did
    approval_deny_reason: str  # loops D8a: LOOP_BODY_DENY_REASON for an agent step in a loop body; absent otherwise
    client_tools: list[dict[str, Any]] | None  # AGUI.7: this turn's client tool declarations, None for a run without
    client_tool_results: list[dict[str, Any]] | None  # AGUI.7: results for the previous turn's pending client calls, or None
    client_tool_pending: list[dict[str, Any]]  # AGUI.7: [{tool_call_id, tool_name}] the previous turn ended with; [] for a first turn or a standalone run
    client_turn_chain: list[dict[str, Any]]  # AGUI.7: earlier turns of this logical turn (client_tools.logical_turn_texts), only for a memory spec
    scorers: list[dict[str, Any]]  # W2.3: the agent's attached scorers, only for a top-level run that has any
    inbox: bool  # agent messages: the run has safe points (a linked child's thread, or it may start background children)
    ask_parent: bool  # a linked child that is offered `ask_parent` (interactive approval mode only)
    builtin: bool  # Architect: whether the agent row is built in (only those may use `architect.*` tools)
    read_only: bool  # the built-in Architect's run for a person who may only read; absent otherwise


@DBOS.step(name="eap.start_run", **DB_STEP_RETRY)
async def start_run_step(
    run_id: str,
    tenant_id: str,
    agent_id: str,
    version: int,
    input_text: str,
    spec_json: str | dict[str, Any] | None = None,
) -> RunLink:
    """The run's start: ensures the `runs` row, marks it running, and returns the `RunLink` (recorded with the step, so a
    replayed workflow takes the same branches). Keyword arguments only at call sites: `input_text` and `spec_json` are
    both strings and sit in the opposite order to `agent_run`'s."""
    rt = get_runtime()

    def work() -> dict[str, Any]:
        # The API inserts the row first (client-supplied run_id); this is an idempotent safety net.
        # Raises RunIdConflict if the run_id belongs to another tenant: nothing of theirs is touched.
        # A draft run (version 0) is stored like the API stores it: no version, the snapshot instead.
        draft = version == DRAFT_VERSION and spec_json is not None
        draft_run = draft
        rt.run_store.create_run(
            tenant_id,
            UUID(agent_id),
            None if draft else version,
            input_text,
            UUID(run_id),
            options=RunOptions(
                draft_spec=_spec_dict(spec_json) if draft and spec_json is not None else None,
                model_id=_spec_model_id(spec_json),
            ),
        )
        # running, clearing an ENQUEUE_FAILED_ERROR in the same statement: the API marks a run failed
        # when its enqueue raised, yet DBOS may have accepted it, and then this workflow runs it.
        # A turn that a later turn has overtaken meanwhile stays failed and is not run (False).
        # AC.17 review: a child run (workflow step, eval case) has no recorded model; record the spec's,
        # which is what effective_model_id uses without one (so the run behaves the same).
        started = rt.run_store.mark_running(tenant_id, UUID(run_id), model_id=_spec_model_id(spec_json))
        if started:
            rt.run_store.heartbeat(tenant_id, UUID(run_id))
        run = rt.run_store.get_run(tenant_id, UUID(run_id)) or {}
        resource_id = None
        # Only a memory spec needs it (RM.12): no extra read for any other turn.
        memory_spec = _spec_or_none(spec_json) if spec_json is not None else None
        if run.get("conversation_id") is not None and memory_spec is not None and memory_spec.memory is not None:
            conversation = rt.run_store.get_conversation(tenant_id, run["conversation_id"]) or {}
            resource_id = conversation.get("resource_id")
        # AGUI.7: the client calls the previous turn left pending (only a later turn of a
        # conversation can have any), answered by this turn's client_tool_results.
        client_pending: list[dict[str, Any]] = []
        client_chain: list[dict[str, Any]] = []
        if run.get("conversation_id") is not None and int(run.get("turn") or 0) > 1:
            ag_ui = AgUiStore(rt.engine)
            calls = ag_ui.pending_client_tool_calls(tenant_id, str(run["conversation_id"]), before_run_id=run_id)
            client_pending = pending_link(calls)
            if calls and memory_spec is not None and memory_spec.memory is not None:
                client_chain = _client_turn_chain(rt, ag_ui, tenant_id, str(run["conversation_id"]), calls)
        approval_mode = "interactive"
        approval_deny_reason = None
        if run.get("parent_run_id") is not None:
            parent = rt.run_store.get_run(tenant_id, UUID(str(run["parent_run_id"]))) or {}
            # An agent-tool child (its parent is an agent run) never waits for a person where its
            # caller would not: the mode of the nearest ancestor that is not an agent run applies.
            owner_step_id = run.get("parent_step_id")
            # So does an agent step of a workflow an agent called as a tool (eap_worker.workflow_tools).
            for _ in range(16):
                if parent.get("parent_run_id") is None or parent.get("kind") not in ("agent", "workflow"):
                    break
                above = rt.run_store.get_run(tenant_id, UUID(str(parent["parent_run_id"]))) or {}
                if parent.get("kind") == "workflow" and (
                    above.get("kind") != "agent" or "/" in str(owner_step_id or "")
                ):
                    break
                owner_step_id = parent.get("parent_step_id")
                parent = above
            if parent.get("kind") == "eval":
                approval_mode = "deny"
            elif parent.get("kind") == "workflow" and "/" in str(owner_step_id or ""):
                # Loops D8a: the agent step sits in a loop body (its parent_step_id is the scoped
                # `{S}/{step_id}`; a top-level step id never contains `/`). It never waits.
                approval_mode = "deny"
                approval_deny_reason = LOOP_BODY_DENY_REASON
        # W2.3: the agent's attached scorers, only for a top-level run that has any (an agent
        # without scorers keeps its recorded link and step layout exactly).
        scorers: list[dict[str, Any]] = []
        if run.get("parent_run_id") is None and not draft_run:
            scorers = ScorerStore(rt.engine).attached_to_agent(tenant_id, agent_id)
        # Agent messages: only a run of a linked child's thread, or one that may start background children, has safe
        # points; others keep their recorded link. A linked child is also offered `ask_parent`.
        child = (run.get("parent_run_id") is not None or run.get("conversation_id") is not None) and (
            AgentMessageStore(rt.engine).has_inbox(tenant_id, run_id)
        )
        message_spec = _spec_or_none(spec_json) if spec_json is not None else None
        inbox = child or (message_spec is not None and message_spec.has_background_children())
        link: RunLink = {
            "conversation_id": run.get("conversation_id"),
            "turn": run.get("turn"),
            "resource_id": resource_id,
            "traceparent": run.get("traceparent"),
            "superseded": not started,
            "model_id": run.get("model_id"),
            "request_context": run.get("request_context") or {},
            # An AG-UI turn's free-form client context (eap_worker.client_context); only runs with one
            # have the key, so other recorded outputs are unchanged.
            **({"client_context": run["client_context"]} if run.get("client_context") else {}),
            "model_settings": run.get("model_settings") or {},
            "is_draft": run.get("draft_spec") is not None,
            "approval_mode": approval_mode,
            "approval_timing": read_approval_timing(),
            **({"approval_deny_reason": approval_deny_reason} if approval_deny_reason else {}),
            "client_tools": run.get("client_tools") or None,
            "client_tool_results": run.get("client_tool_results") or None,
            "client_tool_pending": client_pending,
            "client_turn_chain": client_chain,
            **({"scorers": scorers} if scorers else {}),
            **({"inbox": True} if inbox else {}),
            **({"ask_parent": True} if child and approval_mode == "interactive" else {}),
            # Architect: whether the agent row is built in (only those may use `architect.*` tools).
            # Recorded here, not a step of its own (a new step would renumber every later step);
            # a checkpoint without the key (recorded before the Architect) reads as not built in.
            "builtin": rt.agent_is_builtin(tenant_id, agent_id),
        }
        return link

    started = await asyncio.to_thread(work)
    if not started.get("superseded"):
        # Agent-bound grants: the run's start-time set (stored once on the run; nothing while enforcement is off). Not part
        # of this step's recorded output, so no step layout changes.
        parsed = _spec_or_none(spec_json) if spec_json is not None else None
        await ensure_grant_set(rt, tenant_id, run_id, "agent", agent_id, parsed.name if parsed is not None else None)
        # The built-in Architect's run for a person who may only read (a viewer's turn): recorded, so a replay offers
        # the same tools. Absent otherwise (and in older checkpoints): not read-only.
        if (
            started["builtin"]
            and await asyncio.to_thread(rt.agent_is_architect, tenant_id, agent_id)
            and await run_is_read_only(rt, tenant_id, run_id)
        ):
            started["read_only"] = True
    return started


MAX_CLIENT_CHAIN_CALLS = 32  # client calls recorded per chain link (MAX_CLIENT_TOOLS-sized)
MAX_INDEX_INPUT_CHARS = 8_000  # a chain link's input (recall.MAX_INDEX_CHARS)


async def _processed_index_text(spec: AgentSpec, text: str | None) -> str | None:
    """AGUI.7: the client tool lines of a logical turn's index text through the spec's
    deterministic output processors (pii_redact, regex_blocklist, ...), like the answer they join;
    moderation is not run (the index is not a model answer). Pure and off the event loop, no step.
    A block or a failure leaves the lines out of the index (never indexed unprocessed)."""
    if not text or not (spec.output_processors or spec.stream_processors):
        return text
    from eap_schemas.processors import PROCESSOR_SPEC_ADAPTER, ModerationProcessor
    from eap_worker.processors import _apply_segment

    segment = [
        PROCESSOR_SPEC_ADAPTER.dump_python(p, mode="json")
        for p in _output_specs(spec)
        if not isinstance(p, ModerationProcessor)
    ]
    if not segment:
        return text
    try:
        out = await asyncio.to_thread(_apply_segment, "output", segment, text)
    except Exception:  # noqa: BLE001 - never index text the processors did not pass
        return None
    return out["text"]


def _client_turn_chain(
    rt: Any, ag_ui: AgUiStore, tenant_id: str, conversation_id: str, calls: list[Any]
) -> list[dict[str, Any]]:
    """AGUI.7, inside eap.start_run, only for a memory spec whose previous turn ended on client
    calls: the earlier turns of this logical turn, oldest first (the previous turn, and the turns
    before it as long as each ended on client calls; at most MAX_CHAIN_TURNS). Each with its
    processed input (its `run_started.input`), its client calls and the results the turn after it
    recorded (the previous turn's results are this run's, added by the workflow). For the memory
    index of the turn that completes it (client_tools.logical_turn_texts)."""
    chain: list[dict[str, Any]] = []
    later: str | None = None  # the run that holds this link's results (None: this run)
    size = 0
    for _ in range(MAX_CHAIN_TURNS):
        if not calls:
            break
        prev = str(calls[0].run_id)
        start = rt.event_log.get_event(tenant_id, prev, "start")
        results: dict[str, Any] = {}
        if later is not None:
            for call in calls[:MAX_CLIENT_CHAIN_CALLS]:
                event = rt.event_log.get_event(tenant_id, later, f"tool:{call.tool_call_id}:result")
                if event is not None:
                    results[call.tool_call_id] = clip_chain_text((event.data or {}).get("content"))
        link = {
            "input": clip_chain_text((start.data or {}).get("input") if start is not None else None, MAX_INDEX_INPUT_CHARS),
            "calls": [
                {"tool_call_id": c.tool_call_id, "tool_name": c.tool_name, "args_text": clip_chain_text(c.args or {})}
                for c in calls[:MAX_CLIENT_CHAIN_CALLS]
            ],
            "results": results,
        }
        size += chain_link_size(link)
        if chain and size > MAX_CHAIN_CHARS:
            break  # older links are dropped: the checkpoint stays bounded (the newest is always kept)
        chain.insert(0, link)
        later = prev
        calls = ag_ui.pending_client_tool_calls(tenant_id, conversation_id, before_run_id=prev)
    return chain


def max_history_bytes() -> int:
    # DBOS checkpoints the step output; keep it well under the 2 MB guidance.
    return platform_settings.get("EAP_MAX_HISTORY_BYTES")


def _turn_messages(turn: dict[str, Any]) -> list[dict[str, Any]]:
    """A completed turn's messages as JSON: its stored messages, else its input and output."""
    if turn["messages"]:
        return list(turn["messages"])
    ts = turn["created_at"]
    fallback: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart(turn["input"] or "", timestamp=ts)]),
        ModelResponse(parts=[TextPart(turn["output"] or "")], timestamp=ts),
    ]
    return ModelMessagesTypeAdapter.dump_python(fallback, mode="json")


@DBOS.step(name="eap.load_history", **DB_STEP_RETRY)
async def load_history_step(run_id: str, tenant_id: str, conversation_id: str, turn: int) -> list[dict[str, Any]]:
    """The message history for turn `turn`: the conversation's earlier COMPLETED turns, oldest first.

    Built only from durable data (runs.messages of those turns) and checkpointed as this step's
    output, so a recovered workflow gives the agent exactly the history the first attempt had. When
    the history exceeds EAP_MAX_HISTORY_BYTES, the oldest whole turns are left out.
    """
    rt = get_runtime()
    turns = await asyncio.to_thread(rt.run_store.completed_turns_before, tenant_id, conversation_id, turn)
    per_turn = [_turn_messages(t) for t in turns]
    budget = max_history_bytes()
    kept: list[list[dict[str, Any]]] = []
    for messages in reversed(per_turn):
        size = len(json.dumps(messages, default=str))
        if size > budget:
            break
        budget -= size
        kept.append(messages)
    if len(kept) < len(per_turn):
        log.warning("run %s: history truncated to the last %d of %d turns", run_id, len(kept), len(per_turn))
    return [m for messages in reversed(kept) for m in messages]


@DBOS.step(name="eap.append_event", **DB_STEP_RETRY)
async def append_event_step(
    run_id: str,
    tenant_id: str,
    event_key: str,
    type: str,
    data: dict[str, Any],
    usage: dict[str, Any] | None = None,
    request_key: str | None = None,
    conversation: tuple[str, str] | None = None,
    search_guard: dict[str, Any] | None = None,
) -> int:
    """Write one durable event (idempotent per key). `usage` (pricing.request_usage_input) is given
    only for a model request's `model:{n}:final` event, or a moderation outcome's `processor_result`
    event (with `request_key` `moderation:input:{i}` or `moderation:output:{i}:model:{n}`; default: the event key without `:final`):
    the request is priced here, the price and tokens are added to the event's data, and its
    run_model_requests row is written in the event's transaction (first write wins, so a
    re-executed step never re-prices). Same step, same position: a run without usage and a
    checkpoint recorded before usage existed replay unchanged. AC.5: `usage["failed"]` (from
    pricing.fallback_usage) adds a row per failed fallback attempt that reported usage
    (`{request_key}:failed:{k}`), in the same transaction.

    After the run's `end` (loops D12: e.g. the run was cancelled while this step ran), the store
    drops the event (no `seq`, nothing written except the usage rows, whose cost is real) and this
    step still succeeds: it returns the `end` event's seq, so the workflow goes on to its next
    operation (where DBOS stops a cancelled workflow) instead of failing or retrying.

    `conversation` (agent_id, conversation_id), for a post-turn event (`post_turn_done`, P1.C1):
    the event is appended with the conversation row held `FOR KEY SHARE`
    (MemoryStore.append_conversation_event), so nothing is appended to a run whose conversation was
    deleted; then nothing is written and -1 is returned.

    `search_guard` ({kb_id, document_ids}), for a `knowledge.search` tester run's result events
    (P1.C4, eap_worker.search_guard): the event is written in one transaction with FOR SHARE locks on
    the knowledge base and the hits' documents, without the hits of deleted documents (a deleted
    knowledge base makes it an error / run_failed event)."""
    rt = get_runtime()
    if search_guard is not None:
        from eap_worker.search_guard import append_guarded

        seq = await asyncio.to_thread(append_guarded, rt.engine, tenant_id, run_id, event_key, type, data, search_guard)
        crash_point("after_event_write", event_key=event_key)
        return seq
    if conversation is not None:
        agent_id, conversation_id = conversation
        memory_event = MemoryEvent(run_id=run_id, event_key=event_key, type=type, data=dict(data))

        def guarded() -> int:
            store = MemoryStore(rt.engine)
            try:
                store.append_conversation_event(tenant_id, agent_id, str(conversation_id), memory_event)
            except ConversationNotFound:
                return -1
            found = rt.event_log.get_event(tenant_id, run_id, event_key)
            return found.seq if found is not None else -1

        seq = await asyncio.to_thread(guarded)
        crash_point("after_event_write", event_key=event_key)
        return seq
    rows: list[dict[str, Any]] | dict[str, Any] | None = None
    if usage is not None:
        key = request_key or event_key.removesuffix(":final")
        row_list, fields = _usage_rows(key, usage)
        if request_key is None and event_key.startswith("model:"):
            # The model step may have recorded this request already (UsageRecordingModel). If it
            # recorded another execution's usage (a crash between that write and the step's
            # checkpoint), the event reports the stored row, so the two never disagree.
            stored = await asyncio.to_thread(_stored_usage_row, tenant_id, run_id, key)
            if stored is not None and not _same_usage(stored, row_list[0]):
                fields = _usage_fields_from_row(stored)
        data = {**data, **fields}
        rows = row_list if len(row_list) > 1 else row_list[0]
    result = await asyncio.to_thread(rt.event_log.append, tenant_id, UUID(run_id), event_key, type, data, rows)
    if getattr(result, "dropped", False):
        log.info("run %s: event %s not written: the run has already ended", run_id, event_key)
    crash_point("after_event_write", event_key=event_key)
    return result[0].seq


@DBOS.step(name="eap.finish_run", **DB_STEP_RETRY)
async def finish_run_step(
    run_id: str,
    tenant_id: str,
    status: str,
    output: str | None,
    error: str | None,
    messages: list[dict[str, Any]] | None = None,
    output_format: str | None = None,
    search_guard: dict[str, Any] | None = None,
) -> str | None:
    """Set the run's status (and output, error, messages). `output_format` is `json` for a
    structured output's canonical JSON text (AC.4); None leaves runs.output_format NULL (text).
    With `search_guard` (a `knowledge.search` tester run, P1.C4): in one transaction with the
    guard's FOR SHARE locks, the output without deleted documents' hits, or `failed` when the
    knowledge base is gone; returns the status written (None otherwise, as before).

    A refused write is success here (loops D12): when the run already has its terminal status, or
    its `end` fixes another one (a cancel's `run_failed` written before this run's own `end`, which
    was then dropped), RunStore.set_status changes nothing (apart from filling NULL `messages`,
    `output` and `output_format` on a matching end) and returns False. The step logs it and
    returns normally, so a finish that lands after a cancel neither fails nor retries."""
    rt = get_runtime()
    if search_guard is not None:
        from eap_worker.search_guard import finish_guarded

        return await asyncio.to_thread(finish_guarded, rt.engine, tenant_id, run_id, output, search_guard)
    written = await asyncio.to_thread(
        rt.run_store.set_status, tenant_id, UUID(run_id), status, output, error, messages, output_format
    )
    if written is False:
        log.info("run %s: status %s not written: the run's end event already fixed its status", run_id, status)
    if status == "failed":
        # The run store ends a failure as `needs_attention` while a side effect of the run is still reserved: tell
        # the caller, whose result (a child run's, read by its parent) must carry the status the run really has.
        stored = await asyncio.to_thread(rt.run_store.get_run, tenant_id, UUID(run_id))
        if stored is not None and stored["status"] == "needs_attention":
            return "needs_attention"
    return None


@DBOS.step(name="eap.check_budget", **DB_STEP_RETRY)
async def check_budget_step(run_id: str, tenant_id: str, n: int, cap_usd: str) -> str:
    """AC.5: before model request n >= 1 of a spec with `limits.max_cost_usd`. Reads the run's
    recorded cost (every run_model_requests row of THIS run so far: chat, failed fallback attempts,
    moderation, in-turn embeddings; unpriced rows count 0) and raises RunBudgetExceeded (pickle-safe,
    recorded by DBOS, so a replay decides identically) when it is at or over the cap. Returns the
    spent amount as a decimal string."""
    rt = get_runtime()
    spent = await asyncio.to_thread(rt.run_store.recorded_cost_usd, tenant_id, UUID(run_id))
    if spent >= Decimal(cap_usd):
        raise RunBudgetExceeded(spent, cap_usd)
    return format(spent, "f")


async def _heartbeat(run_id: str, tenant_id: str) -> None:
    """Liveness only (not durable): runs.heartbeat_at every 5 s while this process drives the run."""
    rt = get_runtime()
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            await asyncio.to_thread(rt.run_store.heartbeat, tenant_id, UUID(run_id))
        except Exception as exc:  # noqa: BLE001 - a missed heartbeat must never fail the run
            log_failure(log, "heartbeat failed", exc, code="heartbeat_failed", run_id=run_id, tenant_id=tenant_id)


# --------------------------------------------------------------------------- helpers


def _parse_spec(spec_json: str | dict[str, Any]) -> AgentSpec:
    if isinstance(spec_json, str):
        return AgentSpec.model_validate_json(spec_json)
    return AgentSpec.model_validate(spec_json)


def _spec_dict(spec_json: str | dict[str, Any]) -> dict[str, Any]:
    return json.loads(spec_json) if isinstance(spec_json, str) else dict(spec_json)


def _spec_model_id(spec_json: str | dict[str, Any] | None) -> str | None:
    """The spec's model id for the safety-net insert, or None. Never raises: an invalid spec fails
    the run later, inside the run body, with a durable run_failed."""
    if spec_json is None:
        return None
    try:
        spec = _parse_spec(spec_json)
    except Exception:  # noqa: BLE001
        return None
    return model_id_for(spec.model.provider, spec.model.name)


def _message_json(message: ModelMessage) -> dict[str, Any]:
    return ModelMessagesTypeAdapter.dump_python([message], mode="json")[0]


def _find_tool_results(call_ids: set[str], *sources: list[ModelMessage] | list[Any]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for parts in sources:
        for part in parts:
            if isinstance(part, (ToolReturnPart, RetryPromptPart)) and part.tool_call_id in call_ids:
                found.setdefault(part.tool_call_id, part)
    return found


def _call_args_or_none(call: ToolCallPart) -> Any:
    try:
        return call.args_as_dict(raise_if_invalid=True)
    except (ValueError, AssertionError):
        return None


def _all_parts(messages: list[ModelMessage]) -> list[Any]:
    return [p for m in messages if isinstance(m, ModelRequest) for p in m.parts]


def _is_side_effect_unknown(exc: BaseException, seen: set[int] | None = None) -> bool:
    # One `seen` for the whole walk: a group member's __context__ can point back at the group.
    seen = set() if seen is None else seen
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, SideEffectOutcomeUnknown) or type(cur).__name__ == "SideEffectOutcomeUnknown":
            return True
        if isinstance(cur, BaseExceptionGroup):
            if any(_is_side_effect_unknown(e, seen) for e in cur.exceptions):
                return True
        cur = cur.__cause__ or cur.__context__
    return False


def _tool_sources(part: ToolReturnPart) -> list[Any] | None:
    """The structured sources of a platform `retrieve` result (ToolReturn metadata, never sent to
    the model), for the tool_result event; None for every other tool."""
    if part.tool_name != RETRIEVE_TOOL_NAME or part.outcome != "success" or not isinstance(part.metadata, dict):
        return None
    sources = part.metadata.get("sources")
    return to_jsonable_python(sources, fallback=str) if isinstance(sources, list) else None


_TOOL_RESULT_STATUS = {"failed": "error", "retried": "error", "denied": "denied"}


def _result_status(part: ToolReturnPart) -> str:
    if part.outcome == "denied" and refused_tool_error(part.content) is not None:
        return "error"  # nobody denied it: it would have been refused, so no one was asked
    return _TOOL_RESULT_STATUS.get(part.outcome, "ok")


async def _record_tool_results(
    run_id: str,
    tenant_id: str,
    calls: list[ToolCallPart],
    *sources: list[Any],
    client_names: frozenset[str] = frozenset(),
    spec: AgentSpec | None = None,
) -> None:
    """One `tool_result` event per call. AGUI.7: a client tool call without a result (`client_names`)
    is pending (the client executes it; the next turn records its result): no event."""
    results = _find_tool_results({c.tool_call_id for c in calls}, *sources)
    for call in calls:
        part = results.get(call.tool_call_id)
        if part is None and call.tool_name in client_names:
            continue
        if isinstance(part, ToolReturnPart):
            data = {
                "tool_call_id": call.tool_call_id,
                "tool_name": call.tool_name,
                # pydantic-ai 2.x returns a tool's ModelRetry / ToolFailed as a return with outcome
                # 'retried' / 'failed'. AC.6: a denied or timed-out approval is 'denied' (content: the
                # denial message the model read); a call refused before anyone was asked is "error". Other outcomes (interrupted) stay "ok" as before.
                "status": _result_status(part),
                "content": shared_memory.stored_result(
                    call.tool_name, to_jsonable_python(part.content, fallback=str), part.outcome,
                    part.metadata.get("records") if isinstance(part.metadata, dict) else None, spec,
                ),
            }
            sources = _tool_sources(part)
            if sources is not None:
                data["sources"] = sources
        elif isinstance(part, RetryPromptPart):
            data = {
                "tool_call_id": call.tool_call_id,
                "tool_name": call.tool_name,
                "status": "error",
                "content": shared_memory.stored_result(
                    call.tool_name, to_jsonable_python(part.content, fallback=str), "retried", None, spec
                ),
            }
        else:
            data = {"tool_call_id": call.tool_call_id, "tool_name": call.tool_name, "status": "no_result"}
        await append_event_step(run_id, tenant_id, f"tool:{call.tool_call_id}:result", "tool_result", data)


async def _record_processor_results(run_id: str, tenant_id: str, chain: ChainRun, key_suffix: str = "") -> None:
    """One `processor_result` event per processor that ran (`processor:{phase}:{i}{key_suffix}`); a
    moderation outcome's event also records its model request's usage
    (`moderation:{phase}:{i}{key_suffix}`). Output outcomes pass `:model:{n}`, so two responses of a
    run (e.g. an empty answer the agent retries, then the real one) never share a key."""
    for record in chain.records:
        phase = record.data["phase"]
        key = f"processor:{phase}:{record.index}{key_suffix}"
        if record.usage is not None:
            await append_event_step(
                run_id, tenant_id, key, "processor_result", record.data,
                usage=record.usage, request_key=f"moderation:{phase}:{record.index}{key_suffix}",
            )
        else:
            await append_event_step(run_id, tenant_id, key, "processor_result", record.data)
    if chain.blocked_by is not None:
        log.info("run %s: %s", run_id, describe(chain.blocked_by))


def _blocked_error(chain: ChainRun, phase: str) -> Exception:
    record = chain.blocked_by
    index, processor_type = (record.index, str(record.data.get("processor_type"))) if record else (-1, "?")
    if phase == "input":
        return InputBlocked(index, processor_type)
    # AC.4: two object keys that processing made equal: the object no longer fits its schema.
    reason = SCHEMA_INVALID_AFTER_PROCESSING if record and record.data.get("reason") == SCHEMA_INVALID_AFTER_PROCESSING else None
    phase_name = str(record.data.get("phase")) if record and record.data.get("phase") in ("stream", "output") else "output"
    return OutputBlocked(index, processor_type, reason, phase_name)


def _spec_or_none(spec_json: str | dict[str, Any]) -> AgentSpec | None:
    """The spec for the processor decision, or None: an invalid spec fails later, in the run body."""
    try:
        return _parse_spec(spec_json)
    except Exception:  # noqa: BLE001
        return None


# Token caps are enforced by the workflow itself (check_token_limits), not by Pydantic AI: its check
# runs after a response but before the response is handed back, so the billed request would get no
# model_message event and no usage row.
TOKEN_LIMIT_FIELDS = ("max_input_tokens", "max_output_tokens", "max_total_tokens")


class RecordedTokens:
    """AC.5: running input / output / total token counts of a run's recorded usage rows, for the
    token caps (errors.token_limit_breach reads `input_tokens`, `output_tokens`, `total_tokens`).
    `add` takes one response's usage input (pricing.request_usage_input, with `failed`: the failed
    fallback attempts' usage inputs), exactly what eap.append_event records as rows."""

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def add(self, usage: dict[str, Any]) -> None:
        for item in [usage, *(usage.get("failed") or [])]:
            self.input_tokens += int(item.get("input_tokens") or 0)
            self.output_tokens += int(item.get("output_tokens") or 0)


def apply_run_model_settings(spec: AgentSpec, override: dict[str, Any] | None) -> AgentSpec:
    """The spec the run executes: its model settings with the run's overrides (`runs.model_settings`,
    validated by the API, so again here) on top, and `max_steps` folded into the request cap
    (`limits.max_requests`, the smaller of the two), so that a run stopped by it fails
    `usage_limit_exceeded` naming `max_requests`. The spec itself is returned when nothing changes."""
    settings = spec.model_settings
    # The attachment decision rides along in the same JSON but is not a model setting (the worker
    # reads it in eap_worker.attachments).
    override = {k: v for k, v in (override or {}).items() if k != ATTACHMENT_CAPABILITIES_KEY}
    if override:
        settings = ModelSettingsSpec(**{**settings.set_values(), **ModelSettingsSpec.model_validate(override).set_values()})
    steps = settings.max_steps
    if settings is spec.model_settings and steps is None:
        return spec
    update: dict[str, Any] = {"model_settings": settings}
    if steps is not None:
        current = spec.limits
        cap = steps if current is None or current.max_requests is None else min(steps, current.max_requests)
        update["limits"] = (
            UsageLimitsSpec(max_requests=cap) if current is None else current.model_copy(update={"max_requests": cap})
        )
    return spec.model_copy(update=update)


def usage_limits_for(spec: AgentSpec) -> UsageLimits | None:
    """AC.5: Pydantic AI's UsageLimits for the spec's request and tool-call caps, or None (no
    argument: the default UsageLimits, 50 requests, applies as before). An unset max_requests keeps
    50. Token caps are not passed (see token_limits_for)."""
    if spec.limits is None:
        return None
    kwargs = {
        kwarg: value
        for kwarg, value in spec.limits.usage_limits_kwargs().items()
        if kwarg in ("request_limit", "tool_calls_limit")
    }
    return UsageLimits(**kwargs) if kwargs else None


def token_limits_for(spec: AgentSpec) -> dict[str, int]:
    """AC.5: the spec's token caps `{field: cap}` (empty without any), checked by check_token_limits."""
    if spec.limits is None:
        return {}
    return {name: getattr(spec.limits, name) for name in TOKEN_LIMIT_FIELDS if getattr(spec.limits, name) is not None}


def fallback_disabled_by_override(spec: AgentSpec | None, link: dict[str, Any]) -> bool:
    """A spec with fallback models whose run has another (overridden) model: no fallback (AC.5)."""
    if spec is None or not spec.fallback_models:
        return False
    return len(fallback_chain(spec, effective_model_id(spec, link))) == 1


def effective_model_id(spec: AgentSpec, link: dict[str, Any]) -> str:
    """The run's model: the recorded `model_id` from eap.start_run, else (a checkpoint recorded
    before run options, or a row without one) the spec's model."""
    recorded = link.get("model_id")
    if isinstance(recorded, str) and recorded:
        return recorded
    return model_id_for(spec.model.provider, spec.model.name)


def _candidate_value(spec: AgentSpec, output_calls: list[ToolCallPart], text: str) -> Any:
    """The raw structured candidate of a response (tool arguments, or the parsed JSON text in
    native or prompted mode), or None when there is none or it does not parse. Pure. Used ONLY to
    recompute a rejected candidate's error paths (output_retry); never stored or processed, so a
    non-finite number is kept here (schema_errors names its path as "must be a finite number")."""
    if output_calls:
        try:
            return output_calls[0].args_as_dict(raise_if_invalid=True)
        except (ValueError, AssertionError):  # malformed or non-object JSON: Pydantic AI asks again
            return None
    if text:
        return _parse_json_text(text, allow_non_finite=True)
    return None


def _no_constants(name: str) -> Any:
    raise ValueError(name)


def _parse_json_text(text: str, *, allow_non_finite: bool = False) -> Any:
    """`text` as a JSON object or array (NaN and Infinity refused unless `allow_non_finite`), else None."""
    try:
        value = json.loads(text) if allow_non_finite else json.loads(text, parse_constant=_no_constants)
    except ValueError:
        return None
    return value if isinstance(value, (dict, list)) else None


def _structured_args(call: ToolCallPart) -> dict[str, Any] | None:
    """An output call's arguments as a JSON object for leaf processing, or None when they are not
    one: malformed JSON, a non-object, or a non-finite number (NaN and Infinity are not JSON, JSONB
    rejects them, and SpecCapability asks the model again for them). Those are processed as text."""
    try:
        args = call.args_as_dict(raise_if_invalid=True)
    except (ValueError, AssertionError):
        return None
    return None if non_finite_path(args) is not None else args


def _args_text(call: ToolCallPart) -> str:
    """An output call's arguments as the model's text (a dict is dumped as JSON, NaN kept as a token)."""
    if isinstance(call.args, str):
        return call.args
    return json.dumps(call.args or {}, ensure_ascii=False, default=str)


def _is_output_retry(part: Any) -> bool:
    if isinstance(part, ToolReturnPart):
        return part.tool_name == OUTPUT_TOOL_NAME and part.outcome == "retried"
    if isinstance(part, RetryFeedbackPart):
        return True
    return isinstance(part, RetryPromptPart) and part.tool_name in (None, OUTPUT_TOOL_NAME)


def _candidate_errors(spec: AgentSpec, candidate: Any, content: Any = None) -> list[str]:
    """The JSON paths a rejected candidate broke: Pydantic's own error list when it rejected the
    candidate itself, else the schema check's (recomputed: pure). Never values."""
    paths = error_paths(content)
    if paths or spec.output is None or candidate is None:
        return paths
    return list(dict.fromkeys(path for path, _ in schema_errors(spec.output.json_schema, candidate)))


async def _record_output_retry(
    run_id: str, tenant_id: str, spec: AgentSpec, n: int, candidate: Any, parts: list[Any]
) -> list[str] | None:
    """One `output_retry` event (`output:{n}:retry`) when the request after response n asks the
    model again for its output; returns the error paths, or None when it does not."""
    retry = next((p for p in parts if _is_output_retry(p)), None)
    if retry is None:
        return None
    errors = _candidate_errors(spec, candidate, retry.content)
    data: dict[str, Any] = {"model_request": n, "errors": errors}
    info = getattr(retry, "retry", None)
    cause = getattr(info, "cause", None)
    if isinstance(cause, str):
        data["cause"] = cause
    await append_event_step(run_id, tenant_id, f"output:{n}:retry", "output_retry", data)
    return errors


async def _blocked_response(
    run_id: str, tenant_id: str, n: int, usage: Any, chain: ChainRun, extra: dict[str, Any] | None = None
) -> None:
    """A blocked (or failed) response: keep the request's usage, never its content; then fail.
    `extra` (AC.5): the fallback fields (requested_model_id, fallback_index, failed_attempts)."""
    await append_event_step(
        run_id, tenant_id, f"model:{n}:final", "model_message",
        {"model_request": n, "text": "", "blocked": True, **(extra or {})}, usage=usage,
    )
    raise chain.error if chain.error is not None else _blocked_error(chain, "output")


def _output_specs(spec: AgentSpec) -> tuple[Any, ...]:
    """Every processor the output pass runs: the stream processors (live-filtered deltas, implicitly
    also output processors) and then the output processors, in that order."""
    return (*spec.stream_processors, *spec.output_processors)


async def _run_output_phases(
    run_id: str, tenant_id: str, spec: AgentSpec, text: str, *, moderation: bool, suffix: str
) -> ChainRun:
    """The output pass over one response's text: the stream chain (phase `stream`), then the output
    chain on its result. Both record their `processor_result` events (`processor:stream:{i}{suffix}`,
    `processor:output:{i}{suffix}`); a block or failure ends the pass and is the returned chain."""
    chain = ChainRun(text)
    if spec.stream_processors:
        chain = await run_chain(run_id, tenant_id, "stream", spec.stream_processors, text, moderation=False)
        await _record_processor_results(run_id, tenant_id, chain, suffix)
        if chain.text is None:
            return chain
    if spec.output_processors:
        chain = await run_chain(
            run_id, tenant_id, "output", spec.output_processors, chain.text, moderation=moderation
        )
        await _record_processor_results(run_id, tenant_id, chain, suffix)
    return chain


def _patch_logged_args(
    messages: list[dict[str, Any]], logged: dict[tuple[int, str], Any], executed: dict[tuple[int, str], Any]
) -> list[dict[str, Any]]:
    """`messages` with each tool call's arguments replaced by what the log keeps, keyed by (the
    response's request number n, tool_call id) so a provider that reuses ids cannot overwrite an
    earlier response's call. `executed` (StepProcessorCapability's decisions) wins over `logged`."""
    if not logged and not executed:
        return messages
    out: list[dict[str, Any]] = []
    n = 0
    for message in messages:
        if message.get("kind") == "response":
            for part in message.get("parts", []):
                if part.get("part_kind") == "tool-call":
                    key = (n, part.get("tool_call_id"))
                    if key in executed or key in logged:
                        message = processed_output_call(message, key[1], executed.get(key, logged.get(key)))
            n += 1
        out.append(message)
    return out


async def _phase_chains(
    run_id: str, tenant_id: str, spec: AgentSpec, *, key: str, value: Any = None, text: str | None = None
) -> ChainRun:
    """The deterministic output pass of a structured spec over one value (a JSON value) or text: the
    stream chain (phase `stream`), then the output chain, each recorded under its own phase and
    indexes (`processor:stream:{i}{key}`, `processor:output:{i}{key}`). No moderation here."""
    assert spec.output is not None
    structured = value is not None
    chain = ChainRun(value if structured else text)
    for phase, specs in (("stream", spec.stream_processors), ("output", spec.output_processors)):
        if not specs:
            continue
        if structured:
            chain = await run_structured_chain(
                run_id, tenant_id, specs, chain.text, moderation=False, schema=spec.output.json_schema, phase=phase
            )
        else:
            chain = await run_chain(run_id, tenant_id, phase, specs, chain.text, moderation=False)
        await _record_processor_results(run_id, tenant_id, chain, key)
        if chain.text is None:
            break
    return chain


async def _logged_tool_args(
    spec: AgentSpec, calls: list[ToolCallPart], client_names: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """tool_call id -> the arguments the log may keep: the step processors' deterministic chain over
    each call's arguments (what the tool will run with), `{"withheld": ...}` when the chain blocks or
    cannot be applied. Pure (no step, nothing recorded: `StepProcessorCapability` records the
    outcomes); empty without step processors."""
    from eap_schemas.processors import PROCESSOR_SPEC_ADAPTER, ModerationProcessor
    from eap_worker.processors import _apply_segment

    segment = [
        PROCESSOR_SPEC_ADAPTER.dump_python(p, mode="json")
        for p in spec.step_processors
        if not isinstance(p, ModerationProcessor)
    ]
    out: dict[str, Any] = {}
    if not segment:
        return out
    for call in calls:
        # Client (frontend) tool calls never run on the worker and never pass wrap_tool_execute: the
        # client executes the raw arguments, so the log keeps them raw too (it must show what ran).
        if call.tool_name in client_names:
            continue
        args = to_jsonable_python(call.args_as_dict(), fallback=str)
        try:
            done = await asyncio.to_thread(_apply_segment, "step", segment, canonical_json(args))
            new = json.loads(done["text"]) if done["text"] is not None else None
        except Exception:  # noqa: BLE001 - never log what the chain could not check
            new = None
        out[call.tool_call_id] = new if isinstance(new, dict) else {"withheld": "step_processor"}
    return out


async def _process_structured_response(
    run_id: str,
    tenant_id: str,
    spec: AgentSpec,
    n: int,
    message: dict[str, Any],
    text: str,
    output_calls: list[ToolCallPart],
    candidate: bool,
    usage: Any,
    extra: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Output processors over one response of a structured spec (AC.4), before anything of it is
    stored: the deterministic processors on every string leaf of each output candidate (tool
    arguments, or native/prompted JSON text), on plain text otherwise. No moderation here: it runs
    once on the final object. Returns the (message, text) to store; a block writes the blocked
    model_message and raises."""
    suffix = f":model:{n}"
    for k, call in enumerate(output_calls):
        key = suffix if k == 0 else f"{suffix}:{k}"
        args = _structured_args(call)
        if args is not None:
            chain = await _phase_chains(run_id, tenant_id, spec, key=key, value=args)
        else:  # not a finite JSON object: processed as text, stored as the (processed) string
            chain = await _phase_chains(run_id, tenant_id, spec, key=key, text=_args_text(call))
        if chain.text is None:
            await _blocked_response(run_id, tenant_id, n, usage, chain, extra)
        message = processed_output_call(message, call.tool_call_id, chain.text)
    if not text:
        return message, text
    value = _parse_json_text(text) if candidate and not output_calls else None
    key = f"{suffix}:text" if output_calls else suffix
    chain = await _phase_chains(run_id, tenant_id, spec, key=key, value=value, text=text)
    if chain.text is None:
        await _blocked_response(run_id, tenant_id, n, usage, chain, extra)
    text = canonical_json(chain.text) if value is not None else chain.text
    return processed_message(message, text), text


async def _final_structured_output(run_id: str, tenant_id: str, spec: AgentSpec, value: Any) -> Any:
    """The validated object after the output processors' final pass (AC.4): the whole chain in
    list order (moderation once, on the canonical JSON; the deterministic processors are pure, so
    they give what the stored candidate holds), then re-validation against the schema. Records the
    moderation outcomes (and a block) as `processor:output:{i}:final`."""
    assert spec.output is not None
    final = ChainRun(value)
    for phase, specs in (("stream", spec.stream_processors), ("output", spec.output_processors)):
        if not specs or final.text is None:
            continue
        # Moderation only exists in the output chain (the schema refuses it in the stream phase).
        final = await run_structured_chain(
            run_id, tenant_id, specs, final.text, moderation=True, schema=spec.output.json_schema, phase=phase
        )
        shown = [r for r in final.records if r.data.get("processor_type") == "moderation" or r.blocked]
        await _record_processor_results(run_id, tenant_id, ChainRun(final.text, shown, final.error), ":final")
    if final.text is None:
        raise final.error if final.error is not None else _blocked_error(final, "output")
    if schema_errors(spec.output.json_schema, final.text):
        raise OutputBlocked(-1, "output_schema", SCHEMA_INVALID_AFTER_PROCESSING)
    return final.text


from eap_run_store.chat_attachments import ATTACHMENT_CAPABILITIES_KEY  # noqa: E402 (W2.4)
from eap_worker.attachments import resolve_prompt  # noqa: E402 (W2.4)
from eap_worker.pdf_text import pdf_as_text  # noqa: E402


async def _drive_agent(
    run_id: str,
    deps: WorkerDeps,
    input_text: str,
    history: list[ModelMessage] | None = None,
    model_id: str | None = None,
    approvals: ApprovalSettings | None = None,
    client: ClientToolsRun | None = None,
    resume: ClientResume | None = None,
    prompt: Any = None,
    context_block: str = "",
    inbox: bool = False,
) -> tuple[str | None, list[dict[str, Any]], Any, list[str]]:
    """Run the agent on `model_id` (default: the spec's model); returns (output, this run's new
    messages as JSON, output_json, pending client call ids). `approvals` (AC.6): the run's recorded approval options, for
    SpecCapability's wait (default: interactive). For a structured spec (AC.4) `output_json` is the validated,
    processed object and `output` its canonical JSON text; otherwise `output_json` is None.
    AGUI.7: `client` (the run's client tools) adds the ClientToolset and DeferredToolRequests to the
    output type; a run that ends on client calls returns (None, messages, None, their ids).
    `resume` (the previous turn's pending client calls, answered) continues the history's last
    response with its deferred results; then `input_text` "" means no new user message.
    `context_block`: the client context `prompt` starts with, left out of the returned messages.
    `inbox`: messages may reach this run, so each model request is preceded by its safe point."""
    spec = deps.spec
    tenant_id = deps.tenant_id
    settings = ModelSettings(max_retries=0)
    # max_steps (the request limit) and max_retries (the agent's retry budgets) are not request
    # settings: usage_limits_for and retries_for read them from the spec.
    for name, value in spec.model_settings.set_values().items():
        if name not in ("max_steps", "max_retries"):
            settings[name] = value

    if model_id is None:
        model_id = model_id_for(spec.model.provider, spec.model.name)
    # AC.4: only a structured spec passes output_type and retries (a spec without `output` runs as before).
    structured = spec.output is not None
    mode = spec.output.effective_mode() if spec.output is not None else None
    run_options: dict[str, Any] = {}
    if structured:
        run_options = {"output_type": output_type_for(spec)}
    retries = retries_for(spec)
    if retries is not None:
        run_options["retries"] = retries
    if client is not None:
        # AGUI.7 (D10): a client call ends the run with DeferredToolRequests (never executed here).
        run_options["output_type"] = [run_options.get("output_type") or str, DeferredToolRequests]
    if resume is not None:
        run_options["deferred_tool_results"] = resume.results
    client_names = client.names if client is not None else frozenset()
    # The resumed response (the previous turn's, from history) is not this run's: no events for it.
    skip_resumed = resume is not None
    pending_client: list[str] = []
    # AC.5: only a spec with native limits passes usage_limits; the cost cap is ours (check_budget).
    limits = usage_limits_for(spec)
    if limits is not None:
        run_options["usage_limits"] = limits
    token_caps = token_limits_for(spec)
    cap_usd = spec.limits.max_cost_usd if spec.limits is not None else None
    # (model_id,) without fallback or with an override. Not `chain`: that name is a ChainRun below.
    model_chain = fallback_chain(spec, model_id)
    # RM.12: a memory turn stores no copy of the note (eap_worker.memory.scrub_memory_messages).
    memory = memory_of(deps)
    n = 0
    # The model step's usage write (LP.8) reads the request index n from here; n only changes
    # between model requests, so the step sees the n its model:{n}:final event will use.
    request_state: dict[str, Any] = {
        "run_id": run_id, "tenant_id": tenant_id, "model_chain": tuple(model_chain), "model_id": model_id, "n": n,
    }
    request_token = _MODEL_REQUEST.set(request_state)
    pending: list[ToolCallPart] = []
    has_output = bool(spec.stream_processors or spec.output_processors)  # the output pass runs
    logged_all: dict[tuple[int, str], Any] = {}  # step processors: (model request n, tool_call id) -> logged arguments
    processed: dict[int, str] = {}  # model request n -> its processed text (output processors only)
    stored: dict[int, dict[str, Any]] = {}  # structured + output processors: n -> the stored response
    candidates: dict[int, Any] = {}  # structured: n -> its raw candidate (for output_retry paths)
    awaiting_retry: int | None = None  # structured: the response whose retry (if any) comes next
    final_text: str | None = None
    active_run: Any = None  # AC.5: the run, for the limit a UsageLimitExceeded broke
    # AC.5: the token counts the token caps are checked against: the RECORDED usage (what this run's
    # run_model_requests rows hold: the streamed usage guard's corrected count, plus failed fallback
    # attempts that reported usage), not Pydantic AI's raw RunUsage. Rebuilt from the checkpointed
    # responses on replay, so deterministic.
    recorded_tokens = RecordedTokens()
    # AC.6: the run's approval options for SpecCapability's hooks (reset when the agent run ends).
    approval_token = set_approval_settings(approvals or ApprovalSettings())
    client_token = set_client_tools(client)
    try:
        async with agent.iter(
            prompt if prompt is not None else (None if resume is not None and not input_text else input_text),
            message_history=history or None,
            deps=deps,
            model=model_id,
            model_settings=settings,
            **run_options,
        ) as run:
            active_run = run
            async for node in run:
                request_parts = list(node.request.parts) if Agent.is_model_request_node(node) else []
                if pending:
                    await _record_tool_results(
                        run_id, tenant_id, pending, request_parts, _all_parts(run.all_messages()),
                        client_names=client_names, spec=spec,
                    )
                    pending = []
                if awaiting_retry is not None and request_parts:
                    await _record_output_retry(
                        run_id, tenant_id, spec, awaiting_retry, candidates.get(awaiting_retry), request_parts
                    )
                if Agent.is_model_request_node(node) or Agent.is_call_tools_node(node):
                    awaiting_retry = None
                if cap_usd is not None and n >= 1 and Agent.is_model_request_node(node):
                    # AC.5: before model request n (the node runs when the loop advances).
                    await check_budget_step(run_id, tenant_id, n, format(cap_usd, "f"))
                    crash_point("after_check_budget", event_key=f"budget:{n}")
                if inbox and Agent.is_model_request_node(node):
                    # Agent messages: the safe point (no tool call in progress). The node runs when the loop advances.
                    await deliver_inbox(run_id, tenant_id, spec, n, node.request)
                if Agent.is_call_tools_node(node) and skip_resumed:
                    skip_resumed = False  # AGUI.7: the previous turn's response; its calls were recorded then
                    continue
                if Agent.is_call_tools_node(node):
                    # The model request that produced this response is already checkpointed.
                    response: ModelResponse = node.model_response
                    calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
                    # AC.4: the output tool is not a tool call (no tool events); its call is the candidate.
                    output_calls = [c for c in calls if mode == "tool" and c.tool_name == OUTPUT_TOOL_NAME]
                    if output_calls:
                        calls = [c for c in calls if c.tool_name != OUTPUT_TOOL_NAME]
                    text = "".join(p.content for p in response.parts if isinstance(p, TextPart))
                    candidate = bool(output_calls) or (structured and mode != "tool" and not calls and bool(text))
                    if candidate:
                        candidates[n] = _candidate_value(spec, output_calls, text)
                    # The same usage the model step already recorded (_record_usage_in_model_step).
                    usage, fallback_data = _request_usage(model_chain, model_id, response)
                    # AC.5: a fallback attempt's error text (provider body, request) is never stored.
                    message = scrub_failed_attempts_message(_message_json(response))
                    message = scrub_memory_message(message, memory)
                    # AC.5: token caps, from the run's RECORDED usage (this response included, guard-
                    # corrected, failed attempts too: recorded_tokens), decided
                    # BEFORE the output processors, so a response over a cap never triggers their
                    # (billed) moderation request. Its usage row is still written below.
                    recorded_tokens.add(usage)
                    breach = token_limit_breach(token_caps, recorded_tokens) if token_caps else None
                    if breach is not None and has_output:
                        # The text was never checked by the processors: never stored. Usage kept.
                        await append_event_step(
                            run_id, tenant_id, f"model:{n}:final", "model_message",
                            {"model_request": n, "text": "", "withheld": "usage_limit_exceeded", **fallback_data},
                            usage=usage,
                        )
                        raise breach
                    if has_output:
                        # Thinking is model text no processor checks: never stored, for every response.
                        message = strip_thinking(message)
                    if has_output and structured:
                        message, text = await _process_structured_response(
                            run_id, tenant_id, spec, n, message, text, output_calls, candidate, usage,
                            fallback_data,
                        )
                        stored[n] = message
                    elif has_output and text:
                        # Only responses with text: an empty or thinking-only answer has nothing to check
                        # (the agent retries it). Before anything of this response is stored. Moderation
                        # only on the final answer (text and no tool calls).
                        final = not calls
                        chain = await _run_output_phases(
                            run_id, tenant_id, spec, text, moderation=final, suffix=f":model:{n}"
                        )
                        if chain.text is None:
                            # Blocked (or failed): keep the request's usage, never its text.
                            await _blocked_response(run_id, tenant_id, n, usage, chain, fallback_data)
                        text = chain.text
                        message = processed_message(message, text)
                        processed[n] = text
                        if final:
                            final_text = text
                    # Step processors: the log keeps the arguments the chain let through, never the raw ones
                    # (the model saw them; this is about what is stored).
                    logged_args = await _logged_tool_args(spec, calls, client_names)
                    for call_id, args in logged_args.items():
                        message = processed_output_call(message, call_id, args)
                        logged_all[(n, call_id)] = args
                    message = shared_memory.stored_message(message, spec)  # no record text in the log
                    data: dict[str, Any] = {"model_request": n, "text": text, "message": message, **fallback_data}
                    if candidate:
                        data["output_candidate"] = True
                        crash_point("output_candidate", event_key=f"model:{n}:final")
                    await append_event_step(run_id, tenant_id, f"model:{n}:final", "model_message", data, usage=usage)
                    if breach is not None:
                        # AC.5: raised HERE, after the billed response and its usage row are recorded
                        # (Pydantic AI would raise before either), and before its tools run.
                        raise breach
                    for call in calls:
                        await append_event_step(
                            run_id,
                            tenant_id,
                            f"tool:{call.tool_call_id}:call",
                            "tool_call",
                            {
                                "tool_call_id": call.tool_call_id,
                                "tool_name": call.tool_name,
                                "args": shared_memory.stored_args(
                                    call.tool_name,
                                    scrub_memory_tool_args(
                                        call.tool_name,
                                        logged_args.get(call.tool_call_id, to_jsonable_python(call.args_as_dict(), fallback=str)),
                                        memory,
                                    ),
                                    spec,
                                ),
                            },
                        )
                    if client is not None and limits is not None:
                        # AGUI.7: client calls count against max_tool_calls (Pydantic AI counts only
                        # the calls it runs). Checked like its own up-front check for the response's
                        # ungated calls, before any of them runs; invalid ones become retries.
                        valid_client = [
                            c for c in calls
                            if c.tool_name in client_names
                            and await client_args_valid(client.by_name.get(c.tool_name), _call_args_or_none(c))
                        ]
                        if valid_client:
                            gated = approval_required_tool_names(spec) if spec.approvals is not None else set()
                            ungated = [c for c in calls if c.tool_name not in client_names and c.tool_name not in gated]
                            check_client_tool_calls(limits, run.usage, len(ungated) + len(valid_client))
                    pending = calls
                    if structured:
                        awaiting_retry = n
                    n += 1
                    request_state["n"] = n
            if pending:
                await _record_tool_results(
                    run_id, tenant_id, pending, _all_parts(run.all_messages()), client_names=client_names, spec=spec
                )
            assert run.result is not None
            new_messages = scrub_memory_messages(
                scrub_failed_attempts(ModelMessagesTypeAdapter.dump_python(run.result.new_messages(), mode="json")),
                memory,
            )
            if deps.system_context is not None:  # the platform-facts block is rebuilt each run, never stored
                new_messages = strip_system_context_messages(new_messages)
            if wants_supervision_facts(spec):  # the supervision-facts block is appended each run, never stored
                new_messages = strip_supervision_facts_messages(new_messages)
            new_messages = strip_client_context(new_messages, context_block)  # this turn's only, never history
            new_messages = strip_knowledge_images(new_messages)  # the bytes stay in the blob store
            # The stored messages keep the logged arguments too; what the tool really ran with (the
            # capability's decision on the validated arguments) wins over the pre-run recomputation.
            new_messages = _patch_logged_args(new_messages, logged_all, deps.step_decisions)
            new_messages = shared_memory.stored_messages(new_messages, spec)  # after every other rewrite of the calls
            result_output = run.result.output
            if isinstance(result_output, DeferredToolRequests):
                # AGUI.7: only client calls end a run this way (SpecCapability resolves approvals).
                if result_output.approvals:
                    raise RuntimeError("a run ended with unresolved tool approvals")
                pending_client = pending_ids(result_output)
                # AGUI.7: the run's executed calls (approved gated ones included) plus its pending
                # client calls must stay within max_tool_calls.
                check_client_tool_calls(limits, run.usage, len(pending_client))
    except Exception as exc:
        if client is not None and isinstance(exc, UnexpectedModelBehavior) and retries_exhausted(exc):
            # AGUI.7: the model kept breaking a client tool's schema (no name, args or schema kept).
            raise ClientToolArgsInvalid() from None
        if isinstance(exc, UsageLimitExceeded) and active_run is not None:
            # AC.5: name the limit from the run's own counters, not from the message text.
            describe_usage_limit(exc, spec.limits, active_run.usage)
        if len(model_chain) > 1:
            # AC.17: the exhausted request and its attempts (ids only) for run_failed and the trace.
            describe_fallback_exhausted(exc, model_chain, n)
        if spec.output is not None:
            if isinstance(exc, UnexpectedModelBehavior) and "output retries" in str(exc):
                # Retries exhausted: the last candidate's error paths only, never its values.
                errors = _candidate_errors(spec, candidates.get(n - 1))
                raise OutputInvalid(spec.output.effective_max_retries(), tuple(errors)) from None
            if native_output_unsupported(exc):
                raise OutputModeUnsupported(str(mode)) from None
        raise
    finally:
        reset_client_tools(client_token)
        reset_approval_settings(approval_token)
        _MODEL_REQUEST.reset(request_token)
    if pending_client:
        # AGUI.7: no answer yet (the client executes its calls; the next turn continues). The stored
        # messages get the same treatment as an answered turn's.
        if spec.output is not None and has_output:
            new_messages = scrub_retry_inputs(replace_responses(new_messages, stored))
            new_messages = shared_memory.stored_messages(new_messages, spec)  # `stored` holds the responses as logged
        elif has_output:
            new_messages = processed_messages(new_messages, processed, strip_thinking_parts=True)
        return None, new_messages, None, pending_client
    if spec.output is not None:
        value = result_output
        if has_output:
            value = await _final_structured_output(run_id, tenant_id, spec, value)
            new_messages = scrub_retry_inputs(replace_responses(new_messages, stored))
            new_messages = shared_memory.stored_messages(new_messages, spec)
        return canonical_json(value), new_messages, value, []
    if not has_output:
        return result_output, new_messages, None, []
    if final_text is None:  # the answer was never checked: fail closed (not expected to happen)
        raise OutputBlocked(-1, "unchecked")
    return final_text, processed_messages(new_messages, processed, strip_thinking_parts=True), None, []


# --------------------------------------------------------------------------- the workflow


@DBOS.workflow(name=WORKFLOW_NAME)
async def agent_run(
    run_id: str,
    tenant_id: str,
    agent_id: str,
    version: int,
    spec_json: str | dict[str, Any],
    input_text: str,
) -> dict[str, Any]:
    with log_context(tenant_id=tenant_id, run_id=run_id):  # records before run_span carry the ids too
        link: RunLink = await start_run_step(
            run_id=run_id, tenant_id=tenant_id, agent_id=agent_id, version=version,
            input_text=input_text, spec_json=spec_json,
        ) or {}
        if link.get("superseded"):
            # Its hand-off failed (the run is failed with ENQUEUE_FAILED_ERROR) and a later turn has
            # started since (running it now would run two turns at once), or its conversation was
            # deleted meanwhile (a detached run must never write output again). No event, no model
            # call, no tool.
            log.warning("run %s not started: a later turn has started or its conversation was deleted", run_id)
            return {"status": "failed", "error": ENQUEUE_FAILED_ERROR, "error_code": "superseded"}
    with run_span(run_id, tenant_id, agent_id, version, traceparent=link.get("traceparent")) as span:
        log.info("run %s started: tenant=%s agent=%s version=%s", run_id, tenant_id, agent_id, version)
        result = await _run_body(
            run_id=run_id, tenant_id=tenant_id, agent_id=agent_id, version=version,
            spec_json=spec_json, input_text=input_text, link=link,
        )
        await record_spans(run_id, tenant_id)  # Task 16: the finished run's spans (any outcome)
        set_run_outcome(span, result["status"], result.get("error_code"))
        log.info("run %s %s", run_id, result["status"])
        return result


async def _score_run(run_id: str, tenant_id: str, scorers: list[dict[str, Any]], spec: AgentSpec) -> None:
    """Apply the attached scorers (step `eap.score_run`; LLM judges start a workflow of their own);
    never fails the completed run."""
    from eap_worker.observational import is_dbos_control_flow
    try:
        if any(not is_judge(s) for s in scorers):
            await score_run_step(
                run_id, tenant_id, scorers, spec.output.json_schema if spec.output is not None else None
            )
        await start_live_judges(run_id, tenant_id, scorers)
    except Exception as exc:  # noqa: BLE001 - the run is completed; scoring is best effort
        if is_dbos_control_flow(exc):
            raise
        log_failure(log, "scoring failed", exc, code=classify(exc).code, run_id=run_id, tenant_id=tenant_id)


def _check_request_context(spec: AgentSpec, request_context: dict[str, Any] | None) -> None:
    """The run's declared context must satisfy the spec's context fields before the model is called
    (no step: pure and deterministic). The API validates a caller's context, but a workflow agent
    step runs with an empty one, so an agent with a required field fails here. Undeclared keys are
    ignored as in RunDeps. RequestContextInvalid carries no values."""
    if not spec.context_fields:
        return
    try:
        validate_request_context(spec.context_fields, declared_context(spec, request_context))
    except RequestContextError:
        raise RequestContextInvalid() from None


async def _run_body(
    run_id: str,
    tenant_id: str,
    agent_id: str,
    version: int,
    spec_json: str | dict[str, Any],
    input_text: str,
    link: RunLink,
) -> dict[str, Any]:
    started: dict[str, Any] = {"agent_id": agent_id, "version": version, "input": input_text}
    if link.get("is_draft"):
        started["draft"] = True
    # Liveness from here on (not a step): a slow input moderation check must not look stalled.
    heartbeat = asyncio.create_task(_heartbeat(run_id, tenant_id))
    try:
        # Input processors (P0.17), only for a spec that has them: before `start`, so no event, log
        # or message ever holds text they redact or block. Their events follow `start`.
        pre: ChainRun | None = None
        pre_spec = _spec_or_none(spec_json)
        if fallback_disabled_by_override(pre_spec, link):
            started["fallback"] = "disabled_by_override"  # AC.5: the caller chose this model
        if pre_spec is not None and pre_spec.input_processors:
            pre = await run_chain(run_id, tenant_id, "input", pre_spec.input_processors, input_text)
            started["input"] = pre.text if pre.text is not None else WITHHELD_INPUT
            started["input_processed"] = True
        # An AG-UI turn's page context is untrusted input too: the same chain, on its own text, unless the
        # message was already refused. Like the message's, its processed text is what the checkpoint holds.
        context_text = ""
        if pre_spec is not None and pre_spec.accept_client_context:
            context_text = client_context_text(link.get("client_context"))
        context_pre: ChainRun | None = None
        if context_text and pre_spec is not None and pre_spec.input_processors and (pre is None or pre.text is not None):
            context_pre = await run_chain(run_id, tenant_id, "input", pre_spec.input_processors, context_text)
        await append_event_step(run_id, tenant_id, "start", "run_started", started)
        if pre is not None:
            await _record_processor_results(run_id, tenant_id, pre)
            if pre.text is not None:
                input_text = pre.text
        if context_pre is not None:
            await _record_processor_results(run_id, tenant_id, context_pre, CONTEXT_KEY_SUFFIX)
            context_text = context_pre.text or ""
        # The chain that refused the turn (blocked or failed), the message's or the page context's.
        refused = next((c for c in (pre, context_pre) if c is not None and c.text is None), None)
        history: list[ModelMessage] | None = None
        # A memory turn loads its history in eap.load_memory instead (below, after the checks).
        memory_turn = pre_spec is not None and pre_spec.memory is not None and link.get("conversation_id") is not None
        if link.get("conversation_id") is not None and refused is None and not memory_turn:
            history_json = await load_history_step(run_id, tenant_id, link["conversation_id"], link["turn"])
            history = ModelMessagesTypeAdapter.validate_python(history_json)
    except BaseException:
        heartbeat.cancel()
        raise
    try:
        if refused is not None:  # blocked or failed: the main model is never called
            raise refused.error if refused.error is not None else _blocked_error(refused, "input")
        rt = get_runtime()
        spec = apply_run_model_settings(_parse_spec(spec_json), link.get("model_settings"))
        # Model governance: the effective model (an override recorded on the run, else the spec's)
        # is re-checked here, not only at publish or run start, because the policy may have changed
        # since. Fails before any model request is made.
        model_id = effective_model_id(spec, link)
        provider, _, model_name = model_id.partition(":")
        rt.settings.allowed_models.check(provider, model_name)
        for member in fallback_chain(spec, model_id)[1:]:
            # AC.5: a fallback removed from the allowlist after publish fails closed here.
            fallback_provider, _, fallback_name = member.partition(":")
            rt.settings.allowed_models.check(fallback_provider, fallback_name)
        check_no_hidden_tools(spec)  # knowledge.search is for tool runs only
        builtin = bool(link.get("builtin"))
        check_spec_tools(spec, rt.registry, rt.allowed_tools_for(builtin=builtin))
        # The always-gated tools (the Architect's, secrets.request) run only behind a recorded approval: a spec that lists one
        # without its approvals entry never starts (the seed and the API keep them in step).
        for ungated in ungated_always_gated_tools(spec.tools, spec.approvals.tools if spec.approvals else None):
            raise ToolNotAllowedError(ungated)
        request_context = link.get("request_context") or None
        _check_request_context(spec, request_context)
        deps = rt.deps_for(run_id, tenant_id, spec, request_context, builtin=builtin)
        if link.get("read_only"):
            deps = dataclasses.replace(deps, read_only=True)
        if spec.knowledge_bases:  # whether the model is offered view_knowledge_image
            deps = dataclasses.replace(deps, model_id=model_id)
        if link.get("ask_parent"):
            deps = dataclasses.replace(deps, ask_parent=True)
        if spec.memory is not None and link.get("conversation_id") is not None:
            # RM.12: the turn's memory snapshot (recorded), then its instructions block and tools.
            loaded = await load_memory_step(
                run_id, tenant_id, agent_id, str(link["conversation_id"]), int(link["turn"]),
                spec.memory.model_dump(mode="json"),
            )
            history = ModelMessagesTypeAdapter.validate_python(loaded["history"])
            recall = None
            if spec.memory.semantic_recall is not None:
                # RM.14: pre-turn recall on the processed input (recorded; never fails the turn).
                recall = await recall_before_turn(
                    run_id, tenant_id, agent_id, str(link["conversation_id"]), int(link["turn"]), spec,
                    input_text, loaded,
                )
            deps = with_memory(deps, memory_context(spec, agent_id, link["conversation_id"], loaded, recall))
        if wants_system_context(spec, builtin):
            # System-aware Architect: the platform-facts block, built once (recorded) and fixed for the run.
            context = await load_system_context_step(run_id, tenant_id)
            await append_event_step(
                run_id, tenant_id, SYSTEM_CONTEXT_EVENT_KEY, SYSTEM_CONTEXT_EVENT_TYPE, context["provenance"]
            )
            deps = with_system_context(deps, context)
            # Crash-injection tests: the context step and its event are recorded; recovery must reuse them.
            crash_point("after_system_context")
        # AGUI.7: this turn's client tools, and the previous turn's pending client calls answered.
        client = client_tools_from_link(link)
        resume = client_resume(link)
        if resume is not None and not resumable(history, resume.results.calls):
            # The pending response is not this history's tail (e.g. memory limits dropped it): the
            # calls cannot be continued; the dangling-tail repair below closes them out.
            log.warning("run %s: %d pending client call(s) not continued", run_id, len(resume.results.calls))
            for data in resume.events:  # every pending id still gets its result event (D10)
                await append_event_step(
                    run_id, tenant_id, f"tool:{data['tool_call_id']}:result", "tool_result",
                    {
                        "tool_call_id": data["tool_call_id"], "tool_name": data.get("tool_name"), "status": "error",
                        "content": NOT_CONTINUED_MESSAGE, "source": CLIENT_SOURCE, "not_continued": True,
                    },
                )
            resume = None
        if resume is None and dangling_tail(history):
            # A pending client call that was never continued (the turn after it failed): Pydantic AI
            # refuses a new prompt on such a history, so the calls get synthesized returns.
            history = repair_messages(history or [])
        if resume is not None:
            for data in resume.events:  # before the first model request (D10)
                await append_event_step(run_id, tenant_id, f"tool:{data['tool_call_id']}:result", "tool_result", data)
        # W2.4: the turn's attached files as prompt parts (text files inlined; images and PDFs binary,
        # a PDF as its extracted text for a model without PDF input).
        prompt = await resolve_prompt(
            rt.run_store.engine, tenant_id, run_id, input_text, model_id, link.get("model_settings"),
            partial(pdf_as_text, run_id, tenant_id),
        ) if input_text else None
        # The processed page context, as user-level reference data of this turn only.
        context_block = render_client_context(context_text)
        if context_block:
            prompt = with_client_context(prompt if prompt is not None else (input_text or None), context_block)
        if (spec.tools or spec.mcp_tools) and await DBOS.patch_async("guarded-tool-calls"):
            # Side-effect calls on the ledger and approval of model-chosen secret references; a run already past
            # this point keeps the calls it recorded (eap_worker.guarded_call).
            deps = dataclasses.replace(deps, guarded_calls=True)
        output, new_messages, output_json, pending_client = await _drive_agent(
            run_id, deps, input_text, history, model_id, ApprovalSettings.from_link(link), client, resume, prompt,
            context_block, inbox=bool(link.get("inbox")),
        )
    except Exception as exc:  # noqa: BLE001 - every failure ends the run with a durable run_failed
        failure = classify(exc)
        status = "needs_attention" if _is_side_effect_unknown(exc) else failure.status
        log_failure(
            log, f"run {status}", exc, code=failure.code, error_type=failure.error_type,
            run_id=run_id, tenant_id=tenant_id,
        )
        heartbeat.cancel()
        failed: dict[str, Any] = {"status": status, "error": failure.error, "error_code": failure.code}
        if failure.data:
            failed.update(failure.data)  # AC.5: {limit, value} / {limit, value, spent_usd} / {cause}
        if failure.reason is not None:
            failed["reason"] = failure.reason  # AC.4: e.g. output_blocked schema_invalid_after_processing
        await append_event_step(run_id, tenant_id, "end", "run_failed", failed)
        status = await finish_run_step(run_id, tenant_id, status, None, failure.error) or status
        return {"status": status, "error": failure.error, "error_code": failure.code}
    finally:
        heartbeat.cancel()
    # End event before the terminal status: a reader that sees a terminal status always finds the
    # complete event log.
    if pending_client:
        # AGUI.7 (D10): the turn ends on client calls; no answer yet, so no post-turn memory step
        # (the next turn, which continues it, runs them).
        await append_event_step(
            run_id, tenant_id, "end", "run_completed", {"output": None, "pending_tool_call_ids": pending_client}
        )
        await finish_run_step(run_id, tenant_id, "completed", None, None, new_messages)
        return {"status": "completed", "output": None, "pending_tool_call_ids": pending_client}
    completed: dict[str, Any] = {"output": output}
    result: dict[str, Any] = {"status": "completed", "output": output}
    if spec.output is not None:  # AC.4: the canonical JSON text plus the object itself
        completed["output_json"] = output_json
        result["output_json"] = output_json
    await append_event_step(run_id, tenant_id, "end", "run_completed", completed)
    await finish_run_step(
        run_id, tenant_id, "completed", output, None, new_messages,
        output_format="json" if spec.output is not None else None,
    )
    if link.get("scorers"):
        # W2.3: the agent's reusable scorers, as `score` events after the run's end.
        await _score_run(run_id, tenant_id, link["scorers"], spec)
    if link.get("conversation_id") is None or not has_post_turn_steps(spec):
        return result
    conversation_id, turn = str(link["conversation_id"]), int(link["turn"])
    indexed = observed = None
    if spec.memory.semantic_recall is not None:
        # RM.14: post-turn index of the processed input and final answer (never fails the turn).
        user_text, answer_text = input_text, output
        if link.get("client_turn_chain"):
            # AGUI.7: this turn completes a logical turn that began with client calls: index all of
            # it (the original question, the client calls and results, the answer), once.
            user_text, tool_text, answer = logical_turn_texts(link["client_turn_chain"], resume, input_text, output)
            tool_text = await _processed_index_text(spec, tool_text)
            answer_text = "\n".join(t for t in (tool_text, answer) if t) or None
        indexed = await index_after_turn(run_id, tenant_id, agent_id, conversation_id, turn, spec, user_text, answer_text)
    if spec.memory.observational is not None:
        # RM.13: post-turn observational memory, after the run is completed (never delays the answer,
        # never fails the turn).
        observed = await observe_after_turn(run_id, tenant_id, agent_id, conversation_id, turn, spec)
    # P1.C: the post-turn steps have reported (`post_turn_done`, Studio stops "Memory updating").
    await finish_post_turn(run_id, tenant_id, agent_id, conversation_id, turn, spec, indexed, observed)
    return result


__all__ = ["agent", "agent_run", "load_history_step", "AGENT_NAME", "TOOLSET_ID"]
