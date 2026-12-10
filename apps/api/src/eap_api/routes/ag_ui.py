"""AG-UI agent endpoints (AGUI.6): an AG-UI client runs a published agent over SSE.

Plan: an internal design note (D2-D5, D7, D9, D13, D16, D18 and "### AGUI.6").

- `POST /api/v1/ag-ui/agents/{agent_id}`: a `RunAgentInput` body, an AG-UI SSE answer. The API
  records the turn and hands it to the worker, then streams the translation of the run's durable
  events (it never runs the agent itself, D1).
- `GET  /api/v1/ag-ui/agents/{agent_id}`: a published version's context fields and whether it
  accepts other `context` entries (what a client should send).
- `GET  /api/v1/ag-ui/agents/{agent_id}/threads/{threadId}`: the thread's messages as AG-UI
  messages (history loading) and its turns, with the AG-UI runId of an unfinished turn.
- `POST /api/v1/ag-ui/agents/{agent_id}/threads/{threadId}/messages`: add messages to a thread without
  running the agent (what happened elsewhere, e.g. a voice call): same authorisation as a run (`ag_ui.append`).
- `GET  /api/v1/ag-ui/agents/{agent_id}/threads/{threadId}/runs/{runId}/stream`: attach to a
  recorded run, from the start or after `Last-Event-ID: {runId}:{seq}` (or `?after=<seq>`).

Auth (D16, the AGUI.3 hand-off): `agui_principal` (an API key or a user), never
`current_principal`; `require_agui_agent` and a tenant-scoped agent lookup give one 404 `Agent not
found` for an unknown agent, another tenant's and one outside the key's allowlist. Every request
re-authenticates; an API key's open stream re-checks its key at most every `key_recheck_s` (60 s)
and ends with `RUN_ERROR unauthorized` once it is revoked or expired (the run continues).

The POST, in order, everything before the stream opens:
1. 404 for the agent; the body guard (D18): 413 past EAP_AGUI_MAX_BODY_BYTES, 415, 422 deeper than
   64, then the unstorable-string check (422) after authentication;
2. `parse_run_agent_input_async` (AGUI.5: 422/413 for the input) and `check_principal_options`
   (403: the draft and a model override need the dev bearer or, for a signed-in user, `edit` on the
   agent; such a user's `resourceId` other than their own does too);
3. a stream slot (429 when the limiter is full);
4. a known runId (`ag_ui_runs`, keyed on the canonical `AgUiInput.thread_id`): the D7 table via
   `plan_stream` (409 for another fingerprint, 400 for a malformed `Last-Event-ID`, the run's
   `end_seq` passed), then the recorded run is launched again (a crash between insert and enqueue
   heals) and streamed. A known runId on an archived agent still attaches;
5. an unknown runId: 404 with a `Last-Event-ID` other than `{runId}:-1` (nothing is recorded;
   `:-1` is a client that lost the stream during the wait below: the new turn, opened as a
   continuation without RUN_STARTED); else a new turn: the D5
   tail is deduped against the thread's recorded `input_message_ids` (AGUI.5 review M1), the
   options are validated (`new_turn_options`: 409 AGENT_ARCHIVED, 404/409/422/413), client tools
   checked against the spec's server tools (422), the thread resolved (D3: a conversation of this
   tenant and agent, else the derived one, created with its `resource_id`; another `resourceId`
   later is 409 resource_mismatch), tool results checked against the pending client calls (422),
   `resume[]` checked against the thread's open and decided interrupts (422), then
   `record_and_launch_turn` with `create_turn(ag_ui_run=AgUiRunWrite(...))`;
5a. (AGUI.8, D15) a `resume[]` (its payloads checked first: 422 `edited_args_unsupported`,
   `resume_payload_invalid`; new user text or tool results beside it are 422
   `resume_with_input`) decides the latest turn's interrupts through the approval service
   (an earlier decision wins and is shown), then records the AG-UI run on that same turn with
   `from_seq` = the latest answered `tool_approval_waiting` seq, and streams the turn from there
   (no new turn, no hand-off);
5b. (AGUI.8, Q5) a new runId without `resume[]` and without new input (the history the client
   already sent, nothing more) while the latest turn has an open interrupt records nothing: the
   stream sends `RUN_STARTED`, `CUSTOM pydanticos.run`, `MESSAGES_SNAPSHOT` (with the gated calls)
   and the open interrupts again as `RUN_FINISHED{outcome: interrupt}`. New user text or tool
   results in that request are 422 `interrupts_open` (before anything is written): the Q5 stream
   would drop them, since its snapshot does not hold them;
6. the previous turn still running (TurnBusy): the stream opens with `RUN_STARTED` and
   `CUSTOM pydanticos.waiting`, waits up to EAP_AGUI_PREVIOUS_TURN_WAIT_S (120 s) for it, then
   records the turn and sends `CUSTOM pydanticos.run` and `MESSAGES_SNAPSHOT` (with the answer the
   client missed) before its own events; a timeout ends with `RUN_ERROR previous_turn_running`.

A client disconnect closes the stream only: the run is the worker's and keeps going.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from eap_observability import log_failure

from eap_api.deps import get_delta_source, get_stream_limiter, get_wake_source
from eap_api.ag_ui.append import AppendInput, derive_append_run_id, parse_append
from eap_api.ag_ui.frames import (
    KEEP_ALIVE,
    custom_frame,
    previous_turn_timeout_frame,
    run_error_frame,
    run_started_frame,
    stream_interrupted_frame,
    unauthorized_frame,
)
from eap_api.ag_ui.input import (
    AGUI_DEPTH_DETAIL,
    AGUI_MAX_BODY_DEPTH,
    AgentThread,
    AgUiInput,
    AgUiInputError,
    NO_NEW_INPUT,
    agui_max_body_bytes,
    check_agent_input,
    check_client_tool_clashes,
    check_principal_options,
    check_resume_covers,
    check_thread_resource,
    check_tool_results,
    derive_agent_run_id,
    fingerprint,
    parse_run_agent_input,
    parse_run_agent_input_async,
    path_safe_id,
    resolve_agent_thread,
    thread_key,
    thread_resource_id,
)
from eap_api.ag_ui.resume_entries import (
    INTERRUPTS_OPEN,
    RESUME_WITH_INPUT,
    ResumeDecision,
    ThreadInterrupts,
    apply_decisions,
    open_approvals,
    resume_decisions,
    thread_interrupts,
    waiting_seq,
)
from eap_api.ag_ui.snapshot import user_message
from eap_api.ag_ui.thread import ThreadView, attachment_parts, build_thread_view
from eap_api.ag_ui.translate import AgUiFormatter, AgUiStreamContext
from eap_api.agent_archive import AGENT_ARCHIVED
from eap_api.attachments_shared import (
    attachment_response,
    created_by_for,
    delete_unsent_attachment,
    read_upload,
    store_upload,
)
from eap_api.service_deps.approvals import AgUiApprovalServiceDep
from eap_api.service_deps.iam import build_access, require_access, require_converse_access
from eap_api.services.approvals import ApprovalService
from eap_api.auth import AgUiPrincipal, AgUiPrincipalDep, feedback_viewer, require_agui_agent
from eap_api.request_guard import guarded_json_route, unstorable_params, unstorable_strings
from eap_api.schemas import ErrorDetail
from eap_api.service_deps.agui import AgUiServiceDep
from eap_api.service_errors import to_http_exception
from eap_api.services.access import Access
from eap_api.services.ag_ui import (
    UNKNOWN_RUN_DETAIL,
    AgUiRunRecord,
    AgUiService,
    TurnBusy,
    TurnRun,
)
from eap_api.services.attachments import max_attachment_bytes
from eap_api.services.errors import ServiceError
from eap_api.sse import (
    DeltaSource,
    StreamLease,
    StreamLimiter,
    StreamSettings,
    TERMINAL_STATUSES,
    get_stream_settings,
    release_stream_slot,
)
from eap_api.streams.formatter import format_stream
from eap_api.streams.native import WakeSource, run_items
from eap_api.streams.resume import LastEventIdError, StreamPlan, parse_last_event_id, plan_stream
from eap_schemas import RunEvent


log = logging.getLogger("eap_api")

PREVIOUS_TURN_WAIT_ENV = "EAP_AGUI_PREVIOUS_TURN_WAIT_S"
DEFAULT_PREVIOUS_TURN_WAIT_S = 120.0
DEFAULT_KEY_RECHECK_S = 60.0
APPEND_RETRY_AFTER_S = 5
STREAM_LIMIT_DETAIL = "Concurrent SSE stream limit reached; retry after another stream closes"
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
MAX_PATH_ID_CHARS = 256

# D18: 2 MiB (EAP_AGUI_MAX_BODY_BYTES), depth 64. No storable check in the route class: that check
# depends on `current_principal`, which refuses API keys; `_checked_json_body` runs it after
# `agui_principal` instead (the AGUI.3 hand-off).
AgUiRoute = guarded_json_route(
    max_body_bytes=agui_max_body_bytes,
    max_depth=AGUI_MAX_BODY_DEPTH,
    depth_detail=AGUI_DEPTH_DETAIL,
    check_storable=False,
)

router = APIRouter(
    prefix="/ag-ui",
    tags=["ag-ui"],
    responses={401: {"model": ErrorDetail}, 404: {"model": ErrorDetail}},
    route_class=AgUiRoute,
)


# --------------------------------------------------------------------------- settings and stores


@dataclass(frozen=True)
class AgUiRouteSettings:
    """`previous_turn_wait_s`: how long a new run waits for the thread's previous turn (D7);
    `key_recheck_s`: how often an API key's open stream re-checks its key (AGUI.3 review)."""

    previous_turn_wait_s: float = DEFAULT_PREVIOUS_TURN_WAIT_S
    key_recheck_s: float = DEFAULT_KEY_RECHECK_S


def get_agui_settings() -> AgUiRouteSettings:
    try:
        wait = float(os.environ.get(PREVIOUS_TURN_WAIT_ENV, DEFAULT_PREVIOUS_TURN_WAIT_S))
    except ValueError:
        wait = DEFAULT_PREVIOUS_TURN_WAIT_S
    return AgUiRouteSettings(previous_turn_wait_s=wait if wait >= 0 else DEFAULT_PREVIOUS_TURN_WAIT_S)


@dataclass
class _Ctx:
    """What one request needs: the service, the caller and the agent of the path."""

    svc: AgUiService
    principal: AgUiPrincipal
    agent_id: str
    # Set when only the viewer's Architect exception allows this caller: they continue their own threads only.
    own_threads: Access | None = None
    # The approval service of this caller: set by the POST handlers, the only ones that decide anything.
    approvals: ApprovalService | None = None

    @property
    def tenant_id(self) -> str:
        return self.principal.tenant_id

    @property
    def via_api_key(self) -> bool:
        return self.principal.is_api_key

    def key(self, thread_id: str, run_id: str) -> dict[str, str]:
        return {
            "scope_kind": "agent",
            "scope_id": self.agent_id,
            "external_thread_id": thread_id,
            "external_run_id": run_id,
        }


def _ctx(svc: AgUiService, principal: AgUiPrincipal, agent_id: str) -> _Ctx:
    return _Ctx(svc=svc, principal=principal, agent_id=agent_id)


# --------------------------------------------------------------------------- request checks


def _agent_id_or_404(principal: AgUiPrincipal, value: str) -> str:
    """The canonical agent UUID of the path; malformed and not allowed are 404 like unknown."""
    try:
        agent_id = str(uuid.UUID(value))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    require_agui_agent(principal, agent_id)
    return agent_id


def _path_id(value: str, detail: str) -> str:
    """A threadId or runId path segment: the same rule as the POST's input (path_safe_id); anything
    else can never have been recorded, so it is 404 like an unknown id."""
    if not value or len(value) > MAX_PATH_ID_CHARS or _CONTROL.search(value) is not None or not path_safe_id(value):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    return value


def _check_params(request: Request) -> None:
    errors = unstorable_params(request)
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=errors)


def _parse_json(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[{"loc": ["body"], "msg": "the body is not valid JSON", "type": "json_invalid"}],
        )


async def _checked_json_body(request: Request) -> Any:
    """The body as JSON, after the storable-string check of the path, query and body (422 with the
    guard's compact list). The route class already enforced size, UTF-8 and depth."""
    _check_params(request)
    raw = await request.body()
    body = await run_in_threadpool(_parse_json, raw) if len(raw) > 256 * 1024 else _parse_json(raw)
    errors = await run_in_threadpool(unstorable_strings, body) if len(raw) > 256 * 1024 else unstorable_strings(body)
    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=errors)
    return body


def _limiter_key(principal: AgUiPrincipal) -> str:
    if principal.is_api_key:
        return f"{principal.tenant_id}:apikey:{principal.key_id}"
    return f"{principal.tenant_id}:{principal.user_id}"


async def _acquire(limiter: StreamLimiter, principal: AgUiPrincipal) -> StreamLease:
    lease = await limiter.acquire_async(_limiter_key(principal))
    if lease is None:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=STREAM_LIMIT_DETAIL)
    return lease


def _plan_or_raise(plan: StreamPlan) -> StreamPlan:
    if plan.status != 200:
        raise HTTPException(status_code=plan.status, detail=plan.detail)
    return plan


# --------------------------------------------------------------------------- reads


def _files_of(c: _Ctx) -> Any:
    return lambda ids: c.svc.attachment_files(c.tenant_id, ids)


def _thread_view(
    c: _Ctx, conversation_id: str, before_turn: int | None = None, later_ids: tuple[str, ...] = ()
) -> ThreadView:
    """The thread's turns below `before_turn` (all when None) as AG-UI messages (D13)."""
    data = c.svc.thread_data(c.tenant_id, c.agent_id, conversation_id, before_turn)
    return build_thread_view(data, _files_of(c), via_api_key=c.via_api_key, later_ids=later_ids)


def _history(c: _Ctx, run: dict[str, Any], record: AgUiRunRecord) -> list[dict[str, Any]]:
    """`AgUiStreamContext.history`: the thread's earlier turns (those this run regenerates left
    out, see build_thread_view), then this run's user message."""
    starter = _starter(c, record)
    out = _thread_view(
        c, str(run["conversation_id"]), before_turn=run["turn"], later_ids=starter.input_message_ids
    ).messages
    if run.get("input"):
        client_id = starter.input_message_ids[0] if starter.input_message_ids else None
        out.append(user_message(starter.external_run_id, run["input"], client_id))
    return attachment_parts(out, _files_of(c), via_api_key=c.via_api_key)


def _starter(c: _Ctx, record: AgUiRunRecord) -> TurnRun:
    return c.svc.starter(c.tenant_id, c.agent_id, record)


def _run_info(run: dict[str, Any]) -> dict[str, Any]:
    """`CUSTOM pydanticos.run`: the native ids Studio reads usage, cost and traces by."""
    return {
        "run_id": str(run["id"]),
        "conversation_id": run.get("conversation_id"),
        "turn": run.get("turn"),
        "trace_id": run.get("trace_id"),
        "model_id": run.get("model_id"),
        "version": run.get("agent_version"),
        "draft": run.get("draft_spec") is not None,
    }


# --------------------------------------------------------------------------- a stream to serve


@dataclass
class _Prepared:
    """A run to stream: the D7 plan, the run row, its AG-UI row, the events up to the plan's
    resume point (prior events) and the history."""

    plan: StreamPlan
    run: dict[str, Any]
    record: AgUiRunRecord
    prior: list[RunEvent]
    history: list[dict[str, Any]]
    # A new run recorded for a re-POST with `{runId}:-1`: open as a continuation (no RUN_STARTED).
    opens_as_continuation: bool = False
    # The D13 message-id prefix: the AG-UI runId that started the turn (None: the record's own).
    prefix: str | None = None
    # A whole stream computed up front (the Q5 re-send of the open interrupts): sent as is.
    static_frames: list[str] | None = None


@dataclass
class _Wait:
    """A new turn that must wait for the thread's previous turn (`busy_run_id`)."""

    busy_run_id: str
    new_turn: "_NewTurn"
    # The client already holds RUN_STARTED (a re-POST with `{runId}:-1` after losing the stream
    # during an earlier wait): the stream starts with CUSTOM pydanticos.waiting.
    continuation: bool = False


def _prepare_known(c: _Ctx, record: AgUiRunRecord, *, same_fingerprint: bool, last_event_id: str | None,
                   relaunch: bool) -> _Prepared:
    run = c.svc.get_run(c.tenant_id, uuid.UUID(record.run_id))
    if run is None:  # deleted with its conversation's runs: the row cascades, so never expected
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=UNKNOWN_RUN_DETAIL)
    events = c.svc.list_events(c.tenant_id, uuid.UUID(record.run_id))
    plan = _plan_or_raise(
        plan_stream(
            run_id=record.external_run_id,
            recorded=True,
            same_fingerprint=same_fingerprint,
            created_now=False,
            from_seq=record.from_seq,
            last_event_id=last_event_id,
            max_seq=events[-1].seq if events else None,
            end_seq=c.svc.end_seq(c.tenant_id, record),
        )
    )
    if relaunch:
        # The POST of a known runId re-sends the hand-off: a crash between insert and enqueue heals.
        run = c.svc.relaunch_turn(c.tenant_id, run)
    upto = plan.after_seq if plan.mode == "continue" else record.from_seq
    return _Prepared(
        plan=plan, run=run, record=record, prior=[e for e in events if e.seq <= upto], history=_history(c, run, record),
        prefix=_starter(c, record).external_run_id,
    )


def _fresh(c: _Ctx, run: dict[str, Any], record: AgUiRunRecord, created: bool) -> _Prepared:
    plan = _plan_or_raise(
        plan_stream(
            run_id=record.external_run_id,
            recorded=True,
            same_fingerprint=True,
            created_now=created,
            from_seq=record.from_seq,
            last_event_id=None,
            max_seq=None,
        )
    )
    prior = c.svc.list_events(c.tenant_id, uuid.UUID(record.run_id)) if record.from_seq >= 0 else []
    return _Prepared(
        plan=plan, run=run, record=record, prior=[e for e in prior if e.seq <= record.from_seq],
        history=_history(c, run, record), prefix=_starter(c, record).external_run_id,
    )


@dataclass
class _NewTurn:
    """A validated new turn, recorded by `_record` (now, or after the previous-turn wait)."""

    mapped: AgUiInput  # as sent: its fingerprint keys the runId
    effective: AgUiInput  # after the tail dedupe: what the turn runs
    conversation_id: str
    native_run_id: str
    fingerprint: str
    # Decided once when the request was validated (before any previous-turn wait); recorded on the run.
    attachment_capabilities: dict[str, Any] | None = None


def _without_users(body: dict[str, Any], messages: list[Any], drop: set[str]) -> AgUiInput:
    kept = [
        m
        for m in messages
        if not (isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("id"), str) and m["id"] in drop)
    ]
    return parse_run_agent_input({**body, "messages": kept})


def _without_appended(body: Any, mapped: AgUiInput, appended: tuple[set[str], set[str]]) -> tuple[Any, AgUiInput]:
    """The request without what an append already gave the thread (its user messages and the tool results it
    carried): a client that re-sends its history must not run them. Unlike a run's message, an appended one is never
    regenerated; a request with nothing else is 422 `no_new_input`."""
    user_ids, call_ids = appended
    sent_calls = {r.tool_call_id for r in mapped.tool_results}
    if not (user_ids & set(mapped.input_message_ids) or call_ids & sent_calls):
        return body, mapped
    kept = [
        m
        for m in body["messages"]
        if not (
            isinstance(m, dict)
            and (
                (m.get("role") == "user" and isinstance(m.get("id"), str) and m["id"] in user_ids)
                or (m.get("role") == "tool" and isinstance(m.get("toolCallId"), str) and m["toolCallId"] in call_ids)
            )
        )
    ]
    body = {**body, "messages": kept}
    return body, parse_run_agent_input(body)


def _deduped(body: Any, mapped: AgUiInput, recorded_runs: list[tuple[str, ...]]) -> AgUiInput:
    """The input without the tail's user messages already recorded for this thread (AGUI.5
    review M1): after a lost stream, a plain client's next message re-sends the previous user
    message too, because it never got the answer.

    When nothing new would remain, the request is a regenerate: it re-runs the user messages of
    the **latest** recorded run that holds any of the tail's ids, and only those (an earlier
    turn's message the tail still carries, e.g. [u1, u2] after a lost stream, stays deduped).
    The new turn then has exactly that run's ids, so it supersedes that turn alone in snapshots
    (`AgUiService.thread_view`)."""
    recorded = {i for ids in recorded_runs for i in ids}
    if not recorded or not any(i in recorded for i in mapped.input_message_ids):
        return mapped
    messages = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(messages, list):
        return mapped
    try:
        return _without_users(body, messages, recorded)
    except AgUiInputError as exc:
        if exc.code != NO_NEW_INPUT:
            raise
    sent = set(mapped.input_message_ids)
    latest = next((set(ids) for ids in reversed(recorded_runs) if sent & set(ids)), set())
    try:
        return _without_users(body, messages, recorded - latest)
    except AgUiInputError as exc:
        if exc.code == NO_NEW_INPUT:
            return mapped
        raise


def _latest_turn_id(c: _Ctx, conversation_id: str) -> str | None:
    return c.svc.latest_turn_id(c.tenant_id, conversation_id)


def _open_and_decided_interrupts(c: _Ctx, latest: str | None) -> ThreadInterrupts:
    """The interrupts of the thread's latest turn: open tool approvals (of a run that is not
    terminal), and decided or otherwise known ones."""
    if latest is None:
        return ThreadInterrupts([], [], [])
    return thread_interrupts(c.svc.open_and_decided_rows(c.tenant_id, latest), kinds=("tool",))


def _resume_turn(c: _Ctx, mapped: AgUiInput, fp: str, turn_id: str, decisions: list[ResumeDecision]) -> _Prepared:
    """D15 for an agent thread: decide the entries (the decision event, then the wake-up; an
    earlier decision wins), then record this AG-UI run on the same turn from the latest answered
    waiting seq, and stream the turn from there. A crash after deciding: the identical re-POST
    heals while the turn still waits on that batch (the ids are decided, check_resume_covers
    accepts them, `decide` answers `exists`); once the woken turn has opened a new batch, it is 422
    resume_missing_interrupt, and the client recovers through Q5 (a new runId without resume)."""
    assert c.approvals is not None  # the POST handler set it
    apply_decisions(c.approvals, c.tenant_id, decisions, c.principal.default_resource_id)
    events = c.svc.list_events(c.tenant_id, uuid.UUID(turn_id))
    seqs = [s for d in decisions if (s := waiting_seq(events, "tool", d.ref.key)) is not None]
    from_seq = max(seqs) if seqs else (events[-1].seq if events else -1)
    record, created = c.svc.record_resume_run(
        c.tenant_id, c.key(mapped.thread_id, mapped.run_id), turn_id=turn_id, fingerprint=fp, from_seq=from_seq
    )
    run = c.svc.get_run(c.tenant_id, uuid.UUID(turn_id))
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=UNKNOWN_RUN_DETAIL)
    log.info("ag-ui resume %s recorded on run %s: %d decision(s)", mapped.run_id, turn_id, len(decisions))
    return _fresh(c, run, record, created)


def _reinterrupt(
    c: _Ctx, mapped: AgUiInput, fp: str, turn_id: str, interrupts: ThreadInterrupts, *, continuation: bool
) -> _Prepared:
    """Q5 (D15): a new runId without `resume[]` while the latest turn waits for approvals. Nothing
    is recorded; the stream is RUN_STARTED (unless the client holds it, `{runId}:-1`), CUSTOM run,
    MESSAGES_SNAPSHOT (the turn so far, naming the gated calls), one CUSTOM approval_required per
    open approval and RUN_FINISHED with all of them, in the order they were requested."""
    run = c.svc.get_run(c.tenant_id, uuid.UUID(turn_id))
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=UNKNOWN_RUN_DETAIL)
    events = c.svc.list_events(c.tenant_id, uuid.UUID(turn_id))
    max_seq = events[-1].seq if events else -1
    record = AgUiRunRecord(
        tenant_id=c.tenant_id, scope_kind="agent", scope_id=c.agent_id, external_thread_id=mapped.thread_id,
        external_run_id=mapped.run_id, run_id=turn_id, from_seq=max(max_seq, 0), fingerprint=fp,
        input_message_ids=(), created_at=datetime.now(timezone.utc),
    )
    formatter = AgUiFormatter(
        AgUiStreamContext(
            thread_id=mapped.client_thread_id or mapped.thread_id, run_id=mapped.run_id, native_run_id=turn_id,
            kind="agent", from_seq=max_seq, run_info=_run_info(run), history=_history(c, run, record),
            prior_events=events, message_prefix=_starter(c, record).external_run_id,
        )
    )
    approvals = open_approvals(c.svc, c.tenant_id, interrupts.open_rows)
    log.info("ag-ui run %s re-sends %d open interrupt(s) of run %s; nothing recorded",
             mapped.run_id, len(approvals), turn_id)
    return _Prepared(
        plan=StreamPlan(status=200, mode="attach", after_seq=max_seq), run=run, record=record, prior=events,
        history=[], static_frames=formatter.reinterrupt_frames(approvals, run_started=not continuation),
    )


def _ensure_conversation(c: _Ctx, thread: AgentThread, mapped: AgUiInput) -> None:
    if thread.exists:
        return
    resource_id = thread_resource_id(
        mapped.options,
        user_id=c.principal.user_id if not c.principal.is_api_key else None,
        api_key_id=c.principal.key_id if c.principal.is_api_key else None,
    )
    c.svc.ensure_conversation(
        c.tenant_id, c.agent_id, thread.conversation_id, thread.external_thread_id, resource_id
    )


def _check_attachments(c: _Ctx, mapped: AgUiInput, model_id: str) -> dict[str, Any] | None:
    """422 before anything is written (AgUiService.check_attachments); the run's attachment
    capabilities `{image, pdf, source}`, None when the request sends no file."""
    return c.svc.check_attachments(c.tenant_id, created_by_for(c.principal), mapped.attachments, model_id)


def _link_attachments(c: _Ctx, mapped: AgUiInput, run_id: str) -> None:
    """Link each message's uploads to run `run_id` (only the caller's own)."""
    c.svc.link_attachments(c.tenant_id, created_by_for(c.principal), mapped.attachments, run_id)


def _tool_dicts(mapped: AgUiInput) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
    tools = [t.model_dump(mode="json") for t in mapped.client_tools] or None
    results = [r.model_dump(mode="json") for r in mapped.tool_results] or None
    return tools, results


def _record(c: _Ctx, new: _NewTurn) -> _Prepared:
    """Record and hand off the turn (raises TurnBusy while the previous turn runs). Validated
    again under the agent lock, so an archive or a version change during a wait is seen."""
    mapped, effective = new.mapped, new.effective
    key = c.key(mapped.thread_id, mapped.run_id)
    tools, results = _tool_dicts(effective)
    _link_attachments(c, effective, new.native_run_id)  # before the launch: the worker reads them through the turn's message ids
    run, created = c.svc.record_turn(
        c.tenant_id, c.agent_id, conversation_id=new.conversation_id, run_id=new.native_run_id, key=key,
        fingerprint=new.fingerprint, input_message_ids=effective.input_message_ids,
        input_text=effective.input_text, version=effective.options.version,
        request_context=effective.options.request_context, model=effective.options.model,
        model_settings=effective.options.model_settings, attachment_capabilities=new.attachment_capabilities,
        client_tools=tools, client_tool_results=results, context_entries=effective.context,
    )
    record = c.svc.get_ag_ui_run(c.tenant_id, **key)
    assert record is not None  # written with the turn, or by same_fingerprint
    if created:
        log.info("ag-ui run %s recorded: tenant=%s agent=%s", run["id"], c.tenant_id, c.agent_id)
    return _fresh(c, run, record, created)


def _carries_new_input(effective: AgUiInput, seen: list[tuple[str, ...]]) -> bool:
    """The request carries input the thread has not recorded: tool results, or user messages whose
    ids no run of the thread holds. The regenerate of an already recorded tail (`_deduped`) is not."""
    recorded = {i for ids in seen for i in ids}
    return bool(effective.tool_results) or (
        effective.has_user_input and any(i not in recorded for i in effective.input_message_ids)
    )


def _prepare_post(
    c: _Ctx, body: Any, mapped: AgUiInput, last_event_id: str | None, decisions: list[ResumeDecision] | None = None
) -> _Prepared | _Wait:
    """Everything of the POST before the stream opens (see the module docstring)."""
    header = last_event_id.strip() if last_event_id else None
    fp = fingerprint(mapped)
    key = c.key(mapped.thread_id, mapped.run_id)
    native_run_id = derive_agent_run_id(c.tenant_id, c.agent_id, mapped.thread_id, mapped.run_id)
    c.svc.require_agent(c.tenant_id, c.agent_id)  # tenant-scoped: another tenant's agent is 404 before anything else
    record = c.svc.get_ag_ui_run(c.tenant_id, **key)
    if record is None and c.svc.get_run(c.tenant_id, uuid.UUID(native_run_id)) is not None:
        # The turn exists without its AG-UI row (recorded by a path that did not write it):
        # record it now, first writer wins, then treat the runId as known.
        thread = resolve_agent_thread(c.svc, c.tenant_id, c.agent_id, mapped.thread_id)
        seen = c.svc.thread_message_ids(c.tenant_id, c.agent_id, mapped.thread_id)
        unsent, new = _without_appended(body, mapped, c.svc.appended_inputs(c.tenant_id, thread.conversation_id))
        c.svc.require_own_turn(
            c.tenant_id, native_run_id, agent_id=c.agent_id, conversation_id=thread.conversation_id,
            input_text=_deduped(unsent, new, seen).input_text,
        )
        record = c.svc.adopt_turn(
            c.tenant_id, key, run_id=native_run_id, fingerprint=fp, input_message_ids=mapped.input_message_ids
        )
    if record is not None:
        # A replay starts nothing new, so it takes no agent lock (an archive or publish never
        # waits for its event and history loads); an archived agent's runs still attach.
        return _prepare_known(
            c, record, same_fingerprint=record.fingerprint == fp, last_event_id=header, relaunch=True
        )
    continuation = False
    if header:
        # Only `{runId}:-1` may name a runId not recorded yet: a client that lost the stream during
        # the previous-turn wait holds RUN_STARTED alone, and the wait ended with the connection,
        # so nothing was recorded. It is served as the new run, opened as a continuation.
        try:
            continuation = parse_last_event_id(header, mapped.run_id, None) == -1
        except LastEventIdError:
            continuation = False
        if not continuation:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=UNKNOWN_RUN_DETAIL)

    with c.svc.locked_agent(c.tenant_id, c.agent_id) as locked:
        # A new runId: validate everything before anything is written.
        thread = resolve_agent_thread(c.svc, c.tenant_id, c.agent_id, mapped.thread_id)
        seen = c.svc.thread_message_ids(c.tenant_id, c.agent_id, mapped.thread_id)
        unsent, new_input = _without_appended(
            body, mapped, c.svc.appended_inputs(c.tenant_id, thread.conversation_id)
        )
        effective = _deduped(unsent, new_input, seen)
        options = locked.new_turn_options(
            version=effective.options.version,
            request_context=effective.options.request_context,
            model=effective.options.model,
            model_settings=effective.options.model_settings,
            input_text=effective.input_text,
            context_entries=effective.context,
        )
        check_client_tool_clashes(effective.client_tools, options.target.spec)
        attachment_capabilities = _check_attachments(c, effective, options.model_id)
        if thread.exists:
            assert thread.conversation is not None
            if c.own_threads is not None:
                c.svc.require_own_thread(c.own_threads, c.tenant_id, thread.conversation_id)
            check_thread_resource(thread.conversation, effective.options)
            pending = c.svc.pending_client_tool_calls(c.tenant_id, thread.conversation_id, before_run_id=native_run_id)
            latest = _latest_turn_id(c, thread.conversation_id)
            interrupts = _open_and_decided_interrupts(c, latest)
        else:
            pending, latest, interrupts = [], None, ThreadInterrupts([], [], [])
        if interrupts.open and not effective.resume and _carries_new_input(effective, seen):
            # Q5 is for a client that re-POSTs what it already sent; its snapshot would drop this
            # input, and the turn "succeeds" (the person's message vanishes), so refuse it.
            raise AgUiInputError(
                status.HTTP_422_UNPROCESSABLE_CONTENT, INTERRUPTS_OPEN, ["messages"],
                "this thread's latest turn is waiting for an approval; answer it first (resume), then send the message",
            )
        check_tool_results(effective, [p.tool_call_id for p in pending])
        check_resume_covers(effective, interrupts.open, interrupts.decided)
        if effective.resume and (effective.has_user_input or effective.tool_results):
            raise AgUiInputError(
                status.HTTP_422_UNPROCESSABLE_CONTENT, RESUME_WITH_INPUT, ["resume"],
                "a run that answers interrupts may not carry a new user message or tool results",
            )
        if not effective.resume and not interrupts.open:
            # Under the agent lock, so an archive cannot slip in between the check and the thread.
            _ensure_conversation(c, thread, effective)
        # the block ends here: the agent lock is released; _record takes it again

    if effective.resume:
        assert latest is not None  # check_resume_covers accepted ids of the latest turn
        return _resume_turn(c, mapped, fp, latest, decisions or resume_decisions(effective.resume))
    if interrupts.open:
        assert latest is not None
        return _reinterrupt(c, mapped, fp, latest, interrupts, continuation=continuation)

    new = _NewTurn(
        mapped=mapped, effective=effective, conversation_id=thread.conversation_id,
        native_run_id=native_run_id, fingerprint=fp, attachment_capabilities=attachment_capabilities,
    )
    try:
        prepared = _record(c, new)
    except TurnBusy as busy:
        return _Wait(busy_run_id=busy.run_id, new_turn=new, continuation=continuation)
    prepared.opens_as_continuation = continuation
    return prepared


# --------------------------------------------------------------------------- streaming


def _http_error_frame(exc: HTTPException | ServiceError) -> str:
    """A refusal after the stream opened (the previous-turn wait), as `RUN_ERROR`."""
    if isinstance(exc, ServiceError):
        exc = to_http_exception(exc)
    detail = exc.detail
    if isinstance(detail, list) and detail and isinstance(detail[0], dict):
        return run_error_frame(str(detail[0].get("msg") or "The run could not be started."), str(detail[0].get("type") or ""))
    message = detail if isinstance(detail, str) and detail else "The run could not be started."
    code = {
        status.HTTP_404_NOT_FOUND: "not_found",
        status.HTTP_409_CONFLICT: "agent_archived" if detail == AGENT_ARCHIVED else "conflict",
        status.HTTP_413_CONTENT_TOO_LARGE: "input_too_large",
        status.HTTP_422_UNPROCESSABLE_CONTENT: "invalid",
        status.HTTP_503_SERVICE_UNAVAILABLE: "unavailable",
    }.get(exc.status_code, "run_not_started")
    return run_error_frame(message, code)


@dataclass
class _StreamDeps:
    c: _Ctx
    thread_id: str  # the threadId as the client sent it (RUN_STARTED echoes it)
    settings: StreamSettings
    delta_source: DeltaSource
    agui: AgUiRouteSettings
    wake_source: WakeSource


async def static_stream(frames: list[str]) -> AsyncIterator[str]:
    for frame in frames:
        yield frame


def _frames(d: _StreamDeps, p: _Prepared, *, after_wait: bool = False) -> AsyncIterator[str]:
    c = d.c
    if p.static_frames is not None:
        return static_stream(p.static_frames)
    native = uuid.UUID(p.record.run_id)
    items = run_items(
        run_id=p.record.run_id,
        after_seq=p.plan.after_seq,
        load_events=lambda after: c.svc.list_events(c.tenant_id, native, after_seq=after),
        load_run=lambda: c.svc.get_run(c.tenant_id, native),
        delta_source=d.delta_source,
        settings=d.settings,
        load_summary=lambda: c.svc.model_requests(c.tenant_id, p.record.run_id),
        load_feedback=lambda: _viewer_feedback(c, p.record.run_id),
        wake_source=d.wake_source,
    )
    formatter = AgUiFormatter(
        AgUiStreamContext(
            thread_id=d.thread_id,
            run_id=p.record.external_run_id,
            native_run_id=p.record.run_id,
            kind="agent",
            from_seq=p.record.from_seq,
            run_info=_run_info(p.run),
            history=p.history,
            prior_events=p.prior,
            snapshot_on_start=p.plan.mode == "attach",
            message_prefix=p.prefix,
        )
    )
    # After the previous-turn wait the client already holds RUN_STARTED: the continuation opening
    # (CUSTOM pydanticos.run, MESSAGES_SNAPSHOT with the missed answer) follows.
    resume_after = p.plan.after_seq if (p.plan.mode == "continue" or after_wait or p.opens_as_continuation) else None
    return format_stream(items, formatter, resume_after=resume_after)


async def _wait_then_stream(d: _StreamDeps, wait: _Wait) -> AsyncIterator[str]:
    c = d.c
    new = wait.new_turn
    if not wait.continuation:
        yield run_started_frame(d.thread_id, new.mapped.run_id)
    busy = wait.busy_run_id
    yield custom_frame("waiting", {"run_id": busy})
    deadline = time.monotonic() + d.agui.previous_turn_wait_s
    next_keep_alive = time.monotonic() + d.settings.heartbeat_interval
    while True:
        # Woken by the busy run's status write; the fallback poll covers a lost notification.
        async with d.wake_source(busy) as wake:
            while True:
                wake.clear()
                previous = await asyncio.to_thread(c.svc.get_run, c.tenant_id, uuid.UUID(busy))
                if previous is None or previous["status"] in TERMINAL_STATUSES:
                    break
                now = time.monotonic()
                if now >= deadline:
                    yield previous_turn_timeout_frame()
                    return
                if now >= next_keep_alive:
                    yield KEEP_ALIVE
                    next_keep_alive = now + d.settings.heartbeat_interval
                pause = min(d.settings.poll_interval, deadline - now, next_keep_alive - now)
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), max(0.0, pause))
        try:
            prepared = await run_in_threadpool(_record, c, new)
        except TurnBusy as again:  # yet another turn started meanwhile: wait for it too
            busy = again.run_id
            continue
        except (HTTPException, ServiceError) as exc:
            yield _http_error_frame(exc)
            return
        break
    async with aclosing(_frames(d, prepared, after_wait=True)) as frames:
        async for frame in frames:
            yield frame


def _key_active(c: _Ctx) -> bool:
    """The stream's key is still active: a plain read of its row (revoked_at, expires_at), not
    `authenticate`, so the re-check neither needs the secret nor touches last_used_at."""
    return c.svc.key_is_active(c.tenant_id, c.principal.key_id or "")


async def _rechecking_key(stream: AsyncIterator[str], c: _Ctx, interval: float) -> AsyncIterator[str]:
    """An API key's stream: before sending a frame, at most every `interval` seconds, check that
    the key is still active; once it is revoked or expired, `RUN_ERROR unauthorized` replaces the
    frame and the stream ends (never after the run's own terminal frame, which is the last one).
    A check that fails (a database error) ends the stream with `RUN_ERROR stream_interrupted`."""
    next_check = time.monotonic() + interval
    async with aclosing(stream) as frames:
        async for frame in frames:
            if time.monotonic() >= next_check:
                try:
                    active = await run_in_threadpool(_key_active, c)
                except Exception as exc:  # noqa: BLE001 - a failed check must still end the stream cleanly
                    # The run continues; the client resumes (D7) and is re-authenticated then.
                    log_failure(log, "ag-ui key re-check failed", exc, code="agui_key_recheck_failed")
                    yield stream_interrupted_frame()
                    return
                if not active:
                    yield unauthorized_frame()
                    return
                next_check = time.monotonic() + interval
            yield frame


def _response(d: _StreamDeps, stream: AsyncIterator[str], lease: StreamLease) -> StreamingResponse:
    if d.c.principal.is_api_key:
        stream = _rechecking_key(stream, d.c, d.agui.key_recheck_s)
    return StreamingResponse(release_stream_slot(stream, lease), media_type="text/event-stream", headers=SSE_HEADERS)


# --------------------------------------------------------------------------- routes


@router.post(
    "/agents/{agent_id}",
    response_class=StreamingResponse,
    responses={
        400: {"model": ErrorDetail}, 403: {"model": ErrorDetail}, 409: {"model": ErrorDetail},
        413: {"model": ErrorDetail}, 422: {"model": ErrorDetail}, 429: {"model": ErrorDetail},
        503: {"model": ErrorDetail},
    },
)
async def run_agent(
    agent_id: str,
    request: Request,
    principal: AgUiPrincipalDep,
    svc: AgUiServiceDep,
    approvals: AgUiApprovalServiceDep,
    settings: Annotated[StreamSettings, Depends(get_stream_settings)],
    limiter: Annotated[StreamLimiter, Depends(get_stream_limiter)],
    delta_source: Annotated[DeltaSource, Depends(get_delta_source)],
    wake_source: Annotated[WakeSource, Depends(get_wake_source)],
    agui: Annotated[AgUiRouteSettings, Depends(get_agui_settings)],
    last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    """Run the agent for one AG-UI run (`RunAgentInput`), answering with AG-UI SSE (D2, D7)."""
    agent = _agent_id_or_404(principal, agent_id)
    own_threads = await require_converse_access(request, svc.engine, principal, agent)
    body = await _checked_json_body(request)
    mapped = await parse_run_agent_input_async(body)
    check_agent_input(mapped)
    await run_in_threadpool(
        check_principal_options, mapped.options, build_access(request.app, principal), "agent", agent
    )
    decisions = resume_decisions(mapped.resume)  # the D15 payload rules: 422 before anything else
    # A resume decides the thread's open approvals: the approval service refuses what this caller may not decide, on
    # top of `run`.
    c = replace(_ctx(svc, principal, agent), own_threads=own_threads, approvals=approvals)
    lease = await _acquire(limiter, principal)
    try:
        prepared = await run_in_threadpool(_prepare_post, c, body, mapped, last_event_id, decisions)
    except BaseException:
        lease.release()
        raise
    d = _StreamDeps(c=c, thread_id=mapped.client_thread_id or mapped.thread_id, settings=settings,
                    delta_source=delta_source, wake_source=wake_source, agui=agui)
    if isinstance(prepared, _Wait):
        return _response(d, _wait_then_stream(d, prepared), lease)
    return _response(d, _frames(d, prepared), lease)


def _viewer_feedback(c: _Ctx, run_id: str) -> list[dict[str, Any]]:
    """The viewing user's own feedback on one turn, for the replay (a tenant-mate's rating or comment
    is never sent). API keys have no user, so they see none."""
    viewer = feedback_viewer(c.principal)
    if viewer is None:
        return []
    return c.svc.viewer_feedback(c.tenant_id, run_id, viewer)


def _thread_feedback(c: _Ctx, conversation_id: str) -> dict[str, Any]:
    viewer = feedback_viewer(c.principal)
    if viewer is None:
        return {}
    return c.svc.thread_feedback(c.tenant_id, conversation_id, viewer)


def _thread_json(c: _Ctx, thread_id: str) -> dict[str, Any]:
    c.svc.require_agent(c.tenant_id, c.agent_id)
    thread = resolve_agent_thread(c.svc, c.tenant_id, c.agent_id, thread_key(thread_id))
    view = _thread_view(c, thread.conversation_id) if thread.exists else ThreadView()
    return {
        "threadId": thread_id,
        "conversationId": thread.conversation_id if thread.exists else None,
        "messages": view.messages,
        "runs": view.runs,
        "activeRunId": view.active_run_id,
        # The caller's thumbs on this thread's assistant messages: {messageId: {rating, comment, updated_at}}.
        "feedback": _thread_feedback(c, thread.conversation_id) if thread.exists else {},
    }


@router.get("/agents/{agent_id}", responses={409: {"model": ErrorDetail}, 422: {"model": ErrorDetail}})
async def get_agent_info(
    agent_id: str,
    request: Request,
    principal: AgUiPrincipalDep,
    svc: AgUiServiceDep,
    version: Annotated[int | None, Query(ge=1, le=2**31 - 1)] = None,
) -> JSONResponse:
    """`{agentId, name, version, contextFields, acceptClientContext, clientContextMaxBytes}` of a
    published version (the latest without `version`): what to send in `context` or
    `forwardedProps.pydanticos.requestContext`."""
    agent = _agent_id_or_404(principal, agent_id)
    await require_access(request, principal, "read", "agent", agent)
    _check_params(request)
    return JSONResponse(content=await run_in_threadpool(svc.agent_info, principal.tenant_id, agent, version))


@router.get("/agents/{agent_id}/threads/{thread_id}")
async def get_thread(
    agent_id: str, thread_id: str, request: Request, principal: AgUiPrincipalDep, svc: AgUiServiceDep
) -> JSONResponse:
    """The thread's messages (AG-UI shape, D13 ids) for history loading, its turns, and
    `activeRunId`: the AG-UI runId of an unfinished turn to attach to (else null). An unknown
    thread is empty (200), like a thread before its first run."""
    agent = _agent_id_or_404(principal, agent_id)
    await require_access(request, principal, "read", "agent", agent)
    _check_params(request)
    thread_id = _path_id(thread_id, "Thread not found")
    c = _ctx(svc, principal, agent)
    return JSONResponse(content=await run_in_threadpool(_thread_json, c, thread_id))


def _append(c: _Ctx, thread_id: str, new: AppendInput) -> bool:
    """Resolve the thread as a run does (D3), then add the messages. True when they were added now."""
    c.svc.require_agent(c.tenant_id, c.agent_id)
    thread = resolve_agent_thread(c.svc, c.tenant_id, c.agent_id, thread_key(thread_id))
    resource_id = None
    if thread.conversation is not None:
        if c.own_threads is not None:
            c.svc.require_own_thread(c.own_threads, c.tenant_id, thread.conversation_id)
        check_thread_resource(thread.conversation, new.options)
    else:
        resource_id = thread_resource_id(
            new.options,
            user_id=c.principal.user_id if not c.principal.is_api_key else None,
            api_key_id=c.principal.key_id if c.principal.is_api_key else None,
        )
    return c.svc.append_messages(
        c.tenant_id, c.agent_id, conversation_id=thread.conversation_id, exists=thread.exists,
        external_thread_id=thread.external_thread_id, resource_id=resource_id,
        run_id=derive_append_run_id(c.tenant_id, c.agent_id, thread.conversation_id, new.append_id),
        append_id=new.append_id, source=new.source, fingerprint=new.fingerprint(), messages=new.messages,
        tool_results=new.tool_results,
    )


@router.post(
    "/agents/{agent_id}/threads/{thread_id}/messages",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "this appendId with this body was already added"}, 403: {"model": ErrorDetail},
        409: {"model": ErrorDetail}, 413: {"model": ErrorDetail}, 422: {"model": ErrorDetail},
    },
)
async def append_messages(
    agent_id: str, thread_id: str, request: Request, principal: AgUiPrincipalDep, svc: AgUiServiceDep
) -> JSONResponse:
    """Add messages to a thread without running the agent: `{appendId, source, messages, resourceId?}` ->
    `{appendId, messages: <count>}` (201; 200 for a retry). 409 with `Retry-After` while the latest turn is queued,
    running or waiting for an approval."""
    agent = _agent_id_or_404(principal, agent_id)
    own_threads = await require_converse_access(request, svc.engine, principal, agent)
    body = await _checked_json_body(request)
    thread_id = _path_id(thread_id, "Thread not found")
    new = parse_append(body)
    await run_in_threadpool(
        check_principal_options, new.options, build_access(request.app, principal), "agent", agent
    )
    c = replace(_ctx(svc, principal, agent), own_threads=own_threads)
    try:
        added = await run_in_threadpool(_append, c, thread_id, new)
    except TurnBusy:
        msg = "the thread's latest turn has not finished; send this again once it has"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=[{"loc": ["body"], "msg": msg, "type": "turn_in_progress"}],
            headers={"Retry-After": str(APPEND_RETRY_AFTER_S)},
        ) from None
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if added else status.HTTP_200_OK,
        content={"appendId": new.append_id, "messages": len(new.messages) + len(new.tool_results)},
    )


def _prepare_attach(c: _Ctx, thread_id: str, run_id: str, last_event_id: str | None) -> _Prepared:
    c.svc.require_agent(c.tenant_id, c.agent_id)
    record = c.svc.get_ag_ui_run(c.tenant_id, **c.key(thread_key(thread_id), run_id))
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=UNKNOWN_RUN_DETAIL)
    return _prepare_known(c, record, same_fingerprint=True, last_event_id=last_event_id, relaunch=False)


@router.get(
    "/agents/{agent_id}/threads/{thread_id}/runs/{run_id}/stream",
    response_class=StreamingResponse,
    responses={400: {"model": ErrorDetail}, 429: {"model": ErrorDetail}},
)
async def attach_run(
    agent_id: str,
    thread_id: str,
    run_id: str,
    request: Request,
    principal: AgUiPrincipalDep,
    svc: AgUiServiceDep,
    settings: Annotated[StreamSettings, Depends(get_stream_settings)],
    limiter: Annotated[StreamLimiter, Depends(get_stream_limiter)],
    delta_source: Annotated[DeltaSource, Depends(get_delta_source)],
    wake_source: Annotated[WakeSource, Depends(get_wake_source)],
    agui: Annotated[AgUiRouteSettings, Depends(get_agui_settings)],
    after: Annotated[int | None, Query()] = None,
    last_event_id: Annotated[str | None, Header()] = None,
) -> StreamingResponse:
    """Attach to a recorded AG-UI run (after a reload, D7): from the start, or a continuation after
    `Last-Event-ID: {runId}:{seq}` (wins) or `?after=<seq>`. Nothing is started."""
    agent = _agent_id_or_404(principal, agent_id)
    await require_access(request, principal, "read", "agent", agent)
    _check_params(request)
    thread_id = _path_id(thread_id, UNKNOWN_RUN_DETAIL)
    run_id = _path_id(run_id, UNKNOWN_RUN_DETAIL)
    header = last_event_id if last_event_id and last_event_id.strip() else (
        f"{run_id}:{after}" if after is not None else None
    )
    c = _ctx(svc, principal, agent)
    lease = await _acquire(limiter, principal)
    try:
        prepared = await run_in_threadpool(_prepare_attach, c, thread_id, run_id, header)
    except BaseException:
        lease.release()
        raise
    d = _StreamDeps(c=c, thread_id=thread_id, settings=settings, delta_source=delta_source,
                    wake_source=wake_source, agui=agui)
    return _response(d, _frames(d, prepared), lease)


# --------------------------------------------------------------------------- attachments (API keys)

# Their own router: the AG-UI route class above reads every write body as capped UTF-8 JSON, which a
# multipart upload (up to EAP_CHAT_ATTACHMENT_MAX_BYTES) is not. include_router keeps each route's class.
_attachment_routes = APIRouter(
    tags=["ag-ui"], responses={401: {"model": ErrorDetail}, 404: {"model": ErrorDetail}}
)


@_attachment_routes.post(
    "/attachments",
    status_code=status.HTTP_201_CREATED,
    responses={413: {"model": ErrorDetail}, 415: {"model": ErrorDetail}, 422: {"model": ErrorDetail}},
)
async def upload_attachment(request: Request, principal: AgUiPrincipalDep, file: UploadFile) -> JSONResponse:
    """Upload a file (multipart field `file`) to reference from a run's message as an `image` or
    `document` part. Same limits and codes as `POST /attachments`; 201 {id, name, media_type, size}."""
    await require_access(request, principal, "write", "tenant", None)
    uploaded = await read_upload(request, file, max_attachment_bytes())
    return await store_upload(request, principal.tenant_id, file, uploaded, created_by_for(principal))


@_attachment_routes.get("/attachments/{attachment_id}", responses={410: {"description": "the blob is gone"}})
async def get_attachment(
    attachment_id: str, request: Request, principal: AgUiPrincipalDep, svc: AgUiServiceDep
) -> Response:
    """The bytes. A key sees what it uploaded and what is linked to a message of a conversation of an
    agent it may use; anything else (and another tenant's) is 404. The dev bearer sees the tenant's."""
    await require_access(request, principal, "read", "tenant", None)
    meta = await run_in_threadpool(
        svc.attachment_for_download, principal.tenant_id, attachment_id,
        created_by=created_by_for(principal), via_api_key=principal.is_api_key,
        agent_ids=None if principal.is_unrestricted else tuple(principal.agent_ids or ()),
    )
    return await attachment_response(request, meta)


@_attachment_routes.delete(
    "/attachments/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={409: {"model": ErrorDetail}},
)
async def delete_attachment(attachment_id: str, request: Request, principal: AgUiPrincipalDep) -> Response:
    """Discard an upload of the caller (the key that made it) before a message sends it: 204; 409
    `attachment_in_use` once a message references it; 404 when unknown, another tenant's or another
    caller's."""
    await require_access(request, principal, "write", "tenant", None)
    return await delete_unsent_attachment(request, principal.tenant_id, attachment_id, created_by_for(principal))


router.include_router(_attachment_routes)


__all__ = ["AgUiRouteSettings", "get_agui_settings", "router"]
