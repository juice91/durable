"""Messages between a supervising run and the agent runs it started in the background (docs/agents/communication.md);
shapes in eap_schemas.agent_messages, all SQL in eap_run_store.agent_messages.

    send_to_child               a platform tool (in the existing call_tool step): one queued message and the sender's
                                event in one transaction, keyed by the tool call
    eap.agent_inbox             a run that is party to a link (`inbox` in eap.start_run's output) runs it before each
                                model request n: it claims what waits, keyed by (run, n), so a re-run answers the same
    (input processors)          the receiving spec's chain, on each body, keys `processor:input:{i}:message:{id}`
    eap.append_event            agent_message:{id}:received, with the body as the model got it
    eap.agent_messages          the scheduled tick: gives up on old messages, asks the API whether each idle child may
    eap.agent_messages.deliver  be woken, creates the follow-up turn (one transaction) and queues it

A message never interrupts a tool call or a model request: it joins the next request as user-level text, one delimited
block per message. A spec without a link has none of these steps.

Settings (read at start and by each tick): EAP_AGENT_MESSAGES_TICK (DBOS cron, seconds first; default every 5 s; `off`
removes the schedule), EAP_AGENT_MESSAGE_MAX_TURNS_PER_HOUR (turns messages may start in one conversation an hour, 30).
Waking a child needs `EAP_API_INTERNAL_URL` and `EAP_SECRETS_KEY`, as run subscriptions do.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx2
from dbos import DBOS
from pydantic_ai import RunContext, ToolFailed
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelRequest, ToolCallPart, UserPromptPart
from pydantic_ai.tools import ToolDefinition
from pydantic_core import SchemaValidator, core_schema

from eap_observability import log_failure
from eap_run_store.agent_messages import AgentMessageStore
from eap_run_store.approvals import decision_event_key
from eap_run_store.run_tokens import message_signing_key, mint_message_token
from eap_schemas import settings as platform_settings
from eap_schemas.agent_messages import (
    APPROVED_WITHOUT_TEXT,
    ASK_PARENT_TOOL_NAME,
    DEFAULT_MAX_TURNS_PER_HOUR,
    QUESTION_DECLINED,
    QUESTION_NOT_AVAILABLE,
    QUESTION_UNANSWERED,
    REPLY_TO_CHILD_TOOL_NAME,
    SEND_TO_CHILD_TOOL_NAME,
    AskParentArgs,
    ReplyToChildArgs,
    SendToChildArgs,
    event_key,
    messages_prompt,
    reply_topic,
)
from eap_schemas.agent_run import AgentRunArgs
from eap_schemas.approvals import DEFAULT_APPROVAL_TIMEOUT_HOURS
from eap_worker.db_retry import DB_STEP_RETRY
from eap_worker import run_queue
from eap_worker.cancel_reconcile import valid_cron
from eap_worker.control_bridge import API_URL_ENV
from eap_worker.crash import crash_point
from eap_worker.platform_tools import PlatformTool
from eap_worker.runtime import get_runtime

log = logging.getLogger("eap_worker.agent_messages")

WORKFLOW_NAME = "eap.agent_messages"
SCHEDULE_NAME = "eap.agent_messages"
DELIVER_STEP = "eap.agent_messages.deliver"
INBOX_STEP = "eap.agent_inbox"

SCHEDULE_ENV = "EAP_AGENT_MESSAGES_TICK"
MAX_TURNS_ENV = "EAP_AGENT_MESSAGE_MAX_TURNS_PER_HOUR"
REPLY_TIMEOUT_ENV = "EAP_AGENT_REPLY_TIMEOUT_SECONDS"
METADATA_KEY = "agent_question"  # ToolDefinition.metadata of the tool the capability runs itself
DEFAULT_SCHEDULE = str(platform_settings.default(SCHEDULE_ENV))
OFF = "off"
AUTHORIZATION_PATH = "/api/v1/internal/agent-messages/authorization"
AUTHORIZATION_TIMEOUT_S = 15.0

_REFUSALS = {
    "agent_message_unknown_child": "No child run with this id was started in the background by you.",
    "agent_message_too_large": "The message is too long (at most 8 KiB). Send less.",
    "agent_message_empty": "The message is empty.",
    "agent_message_queue_full": "The child has too many unread messages; wait for it to read them.",
    "agent_message_limit": "This run has sent as many messages as one run may.",
    "agent_message_child_cancelled": "The child run was cancelled, so it cannot be messaged.",
    "agent_question_unknown": "No run you started is waiting on a question with this id.",
    "agent_question_closed": "The question is no longer waiting for you: it was answered or went to a person.",
    "agent_question_limit": "This run has asked as many questions as one run may. Go on without asking.",
    "agent_question_declined": "A person declined to answer. Do not do what you asked about.",
    "agent_question_unanswered": "Nobody answered in time. Do not assume an answer.",
    "agent_question_not_available": "This run cannot ask: nobody can be asked from here.",
}


# --------------------------------------------------------------------------------- the tool

_SEND_ARGS = SchemaValidator(
    core_schema.typed_dict_schema(
        {
            "run_id": core_schema.typed_dict_field(core_schema.str_schema()),
            "message": core_schema.typed_dict_field(core_schema.str_schema()),
        },
        extra_behavior="forbid",
    )
)


class SendToChildTool(PlatformTool):
    """`send_to_child(run_id, message)`: offered to a spec with a background agent tool."""

    name = SEND_TO_CHILD_TOOL_NAME
    max_retries = 1
    args_validator = _SEND_ARGS

    async def definition(self, ctx: RunContext[Any]) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "Send a message to an agent run you started in the background (the run_id that call returned). A "
                "running child reads it before its next step; a finished child is woken with it. You get no answer "
                "from this call."
            ),
            parameters_json_schema=SendToChildArgs.model_json_schema(),
        )

    async def call(self, args: dict[str, Any], ctx: RunContext[Any], tool_def: ToolDefinition) -> Any:
        if ctx.tool_call_id is None:
            raise ValueError("tool_call_id is required for send_to_child")
        store = AgentMessageStore(get_runtime().engine)
        result = await asyncio.to_thread(
            store.send, ctx.deps.tenant_id, sender_run_id=str(ctx.deps.run_id), tool_call_id=ctx.tool_call_id,
            child_run_id=args["run_id"], body=args["message"],
        )
        if not result["ok"]:
            return {"error": {"code": result["code"], "message": _REFUSALS[result["code"]]}}
        return {"message_id": result["message_id"], "status": "queued"}


_REPLY_ARGS = SchemaValidator(
    core_schema.typed_dict_schema(
        {
            "message_id": core_schema.typed_dict_field(core_schema.str_schema()),
            "body": core_schema.typed_dict_field(core_schema.str_schema()),
        },
        extra_behavior="forbid",
    )
)
_ASK_ARGS = SchemaValidator(
    core_schema.typed_dict_schema(
        {
            "question": core_schema.typed_dict_field(core_schema.str_schema()),
            "needs_person": core_schema.typed_dict_field(core_schema.bool_schema(), required=False),
        },
        extra_behavior="forbid",
    )
)


class ReplyToChildTool(PlatformTool):
    """`reply_to_child(message_id, body)`: offered with send_to_child. The run is woken by AgentQuestionsCapability."""

    name = REPLY_TO_CHILD_TOOL_NAME
    max_retries = 1
    args_validator = _REPLY_ARGS

    async def definition(self, ctx: RunContext[Any]) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "Answer a question a run you started is waiting on: give the id of the question's message block. Your "
                "answer approves nothing by itself. If you cannot or should not decide it, do not answer."
            ),
            parameters_json_schema=ReplyToChildArgs.model_json_schema(),
        )

    async def call(self, args: dict[str, Any], ctx: RunContext[Any], tool_def: ToolDefinition) -> Any:
        store = AgentMessageStore(get_runtime().engine)
        result = await asyncio.to_thread(
            store.reply, ctx.deps.tenant_id, sender_run_id=str(ctx.deps.run_id), question_id=args["message_id"],
            body=args["body"],
        )
        if not result["ok"]:
            return {"error": {"code": result["code"], "message": _REFUSALS[result["code"]]}}
        return {"message_id": result["message_id"], "status": "answered", "run_id": result["child_run_id"]}


class AskParentTool(PlatformTool):
    """`ask_parent(question, needs_person)`: offered to a linked child. Called workflow-side by
    AgentQuestionsCapability, like an agent tool: it waits, so it is never a step."""

    name = ASK_PARENT_TOOL_NAME
    max_retries = 1
    args_validator = _ASK_ARGS

    async def definition(self, ctx: RunContext[Any]) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "Ask whoever started you a question and wait for the answer. Use it when you cannot go on without a "
                "decision or a fact you do not have. A person answers when your parent cannot, or when you set "
                "needs_person."
            ),
            parameters_json_schema=AskParentArgs.model_json_schema(),
            metadata={METADATA_KEY: "ask"},
        )

    async def call(self, args: dict[str, Any], ctx: RunContext[Any], tool_def: ToolDefinition) -> Any:
        raise RuntimeError("ask_parent is called by AgentQuestionsCapability, never by the toolset")


# --------------------------------------------------------------------------------- ask and reply


def reply_timeout_seconds() -> float:
    """EAP_AGENT_REPLY_TIMEOUT_SECONDS: how long a question waits for the parent. Read inside `eap.agent_ask`."""
    return float(platform_settings.get(REPLY_TIMEOUT_ENV))


@DBOS.step(name="eap.agent_ask", **DB_STEP_RETRY)
async def agent_ask_step(
    run_id: str, tenant_id: str, tool_call_id: str, question: str, needs_person: bool
) -> dict[str, Any]:
    """Record the question (idempotent per tool call); the deadline is fixed here."""
    store = AgentMessageStore(get_runtime().engine)
    found = await asyncio.to_thread(
        store.ask, tenant_id, run_id=run_id, tool_call_id=tool_call_id, question=question,
        needs_person=needs_person, reply_timeout=timedelta(seconds=reply_timeout_seconds()),
    )
    if found["ok"]:
        crash_point("after_agent_question", event_key=f"tool:{tool_call_id}")
    return found


@DBOS.step(name="eap.agent_ask_poll", **DB_STEP_RETRY)
async def agent_ask_poll_step(tenant_id: str, question_id: str, expired: bool) -> dict[str, Any]:
    store = AgentMessageStore(get_runtime().engine)
    return await asyncio.to_thread(store.poll_question, tenant_id, question_id, expired=expired)


@DBOS.step(name="eap.agent_ask_person", **DB_STEP_RETRY)
async def agent_ask_person_step(run_id: str, tenant_id: str, tool_call_id: str, question_id: str) -> dict[str, Any]:
    """The person's decision on the question's card, as the question's reply: `answered`, `declined` or `unanswered`."""
    rt = get_runtime()

    def work() -> dict[str, Any]:
        event = rt.event_log.get_event(tenant_id, run_id, decision_event_key("tool", tool_call_id))
        data = dict((event.data if event is not None else None) or {})
        comment = data.get("comment") if isinstance(data.get("comment"), str) else None
        if event is None or event.type == "tool_approval_timed_out":
            return {"status": "unanswered"}
        if event.type != "tool_approved":
            return {"status": "declined", "comment": comment}
        body = comment.strip() if comment and comment.strip() else APPROVED_WITHOUT_TEXT
        store = AgentMessageStore(rt.engine)
        rid = store.answer_by_person(tenant_id, question_id, body)
        return {"status": "answered", "message_id": rid, "body": body}

    return await asyncio.to_thread(work)


async def run_ask_parent(ctx: RunContext[Any], call: ToolCallPart, args: dict[str, Any]) -> Any:
    """One `ask_parent` call (workflow code). The wait holds no queue slot; every read is a step and `recv` is
    recorded, so a replay takes the same path."""
    from eap_worker.capabilities import approvable_tool_call_id, current_approval_settings, wait_for_tool_approvals
    from eap_worker.processors import run_chain
    from eap_worker.workflow import _record_processor_results, append_event_step
    from eap_worker.workflow_run import clock_step

    run_id, tenant_id = str(ctx.deps.run_id), ctx.deps.tenant_id
    spec = ctx.deps.spec
    settings = current_approval_settings()
    if settings.mode == "deny" or not approvable_tool_call_id(call.tool_call_id):
        raise _failed(QUESTION_NOT_AVAILABLE)
    asked = await agent_ask_step(
        run_id, tenant_id, call.tool_call_id, str(args.get("question", "")), bool(args.get("needs_person", False))
    )
    if not asked["ok"]:
        raise _failed(asked["code"])
    question_id = asked["message_id"]
    found: dict[str, Any] = {"status": "person" if asked["route"] == "person" else "waiting"}
    with run_queue.parked(run_id):
        while found["status"] == "waiting":
            found = await agent_ask_poll_step(tenant_id, question_id, False)
            if found["status"] != "waiting":
                break
            remaining = asked["deadline"] - await clock_step()
            if remaining <= 0:
                found = await agent_ask_poll_step(tenant_id, question_id, True)
                break
            # Only a nudge: the next round reads the stored answer, whatever the message says.
            await DBOS.recv_async(reply_topic(run_id), timeout_seconds=min(remaining, settings.poll_seconds))
    answered_by = "parent"
    if found["status"] == "person":
        approvals = getattr(spec, "approvals", None)
        hours = approvals.effective_timeout_hours() if approvals is not None else DEFAULT_APPROVAL_TIMEOUT_HOURS
        card = ToolCallPart(
            tool_name=ASK_PARENT_TOOL_NAME, args={"question": str(args.get("question", ""))},
            tool_call_id=call.tool_call_id,
        )
        await wait_for_tool_approvals(run_id, tenant_id, [card], hours, settings)
        found = await agent_ask_person_step(run_id, tenant_id, call.tool_call_id, question_id)
        answered_by = "person"
        if found["status"] == "declined":
            comment = found.get("comment")
            raise _failed(QUESTION_DECLINED, f" Comment: {comment}" if comment else "")
        if found["status"] == "unanswered":
            raise _failed(QUESTION_UNANSWERED)
    body: str | None = found["body"]
    data: dict[str, Any] = {
        "message_id": found["message_id"], "kind": "reply", "direction": "to_child",
        "peer_run_id": found.get("sender_run_id", run_id), "answered_by": answered_by,
    }
    if spec.input_processors:
        chain = await run_chain(run_id, tenant_id, "input", spec.input_processors, body)
        await _record_processor_results(run_id, tenant_id, chain, f":message:{found['message_id']}")
        body = chain.text
    data |= {"blocked": True} if body is None else {"body": body}
    await append_event_step(
        run_id, tenant_id, event_key(found["message_id"], "received"), "agent_message_received", data
    )
    if body is None:
        raise _failed(QUESTION_DECLINED, " The answer was blocked by this agent's input processors.")
    return {"answer": body, "answered_by": answered_by}


class AgentQuestionsCapability(AbstractCapability[Any]):
    """Runs `ask_parent` workflow-side, and wakes the asking run after a `reply_to_child`; every other tool passes
    through. A run without the messaging tools meets neither."""

    async def wrap_tool_execute(
        self, ctx: RunContext[Any], *, call: ToolCallPart, tool_def: ToolDefinition, args: Any, handler: Any
    ) -> Any:
        if (tool_def.metadata or {}).get(METADATA_KEY) == "ask":
            return await run_ask_parent(ctx, call, args)
        result = await handler(args)
        if (
            tool_def.name == REPLY_TO_CHILD_TOOL_NAME
            and isinstance(result, dict)
            and result.get("status") == "answered"
        ):
            await DBOS.send_async(result["run_id"], {"message_id": result["message_id"]}, reply_topic(result["run_id"]))
        return result

    @classmethod
    def get_serialization_name(cls) -> str | None:
        return None


def _failed(code: str, more: str = "") -> ToolFailed:
    return ToolFailed(f"[{code}] {_REFUSALS[code]}{more}")


# --------------------------------------------------------------------------------- the safe point


@DBOS.step(name=INBOX_STEP, **DB_STEP_RETRY)
async def agent_inbox_step(run_id: str, tenant_id: str, request: int) -> list[dict[str, Any]]:
    """What model request `request` receives (JSON-safe; recorded, so a replay gives the model the same messages)."""
    store = AgentMessageStore(get_runtime().engine)
    found = await asyncio.to_thread(store.claim, tenant_id, run_id, request)
    if found:
        crash_point("after_agent_inbox_claim", event_key=f"inbox:{request}")
    return [
        {
            **{k: m[k] for k in ("id", "direction", "kind", "sender_run_id", "child_run_id", "body")},
            "delivered_at": m["delivered_at"].isoformat(),
            **({"in_input": True} if m.get("in_input") else {}),
        }
        for m in found
    ]


async def deliver_inbox(run_id: str, tenant_id: str, spec: Any, request: int, model_request: ModelRequest) -> None:
    """The safe point before model request `request`: add what waits for the run to that request. Workflow code."""
    from eap_worker.processors import run_chain
    from eap_worker.workflow import _record_processor_results, append_event_step

    found = await agent_inbox_step(run_id, tenant_id, request)
    shown: list[dict[str, Any]] = []
    for message in found:
        data: dict[str, Any] = {
            "message_id": message["id"], "kind": message["kind"], "direction": message["direction"],
            "peer_run_id": message["sender_run_id"],
        }
        if message.get("in_input"):  # the turn's input carried it, and its processors already ran on that
            data["in_input"] = True
        else:
            body: str | None = message["body"]
            if spec.input_processors:
                chain = await run_chain(run_id, tenant_id, "input", spec.input_processors, body)
                await _record_processor_results(run_id, tenant_id, chain, f":message:{message['id']}")
                body = chain.text  # None: blocked, or the chain failed; the model never reads it
            if body is None:
                data["blocked"] = True
            else:
                data["body"] = body
                data["model_request"] = request
                shown.append({**message, "body": body})
        await append_event_step(
            run_id, tenant_id, event_key(message["id"], "received"), "agent_message_received", data
        )
    if shown:
        model_request.parts = [
            *model_request.parts,
            UserPromptPart(
                content=messages_prompt(shown),
                timestamp=datetime.fromisoformat(shown[-1]["delivered_at"]),
            ),
        ]


# --------------------------------------------------------------------------------- waking idle children


class AgentMessagesConfigError(ValueError):
    """An invalid agent message setting (raised before DBOS launches)."""


@dataclass(frozen=True)
class AgentMessagesConfig:
    schedule: str = DEFAULT_SCHEDULE
    off: bool = False
    max_turns_per_hour: int = DEFAULT_MAX_TURNS_PER_HOUR

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "AgentMessagesConfig":
        env = os.environ if env is None else env
        schedule = str(platform_settings.get(SCHEDULE_ENV, env))
        try:
            turns = int(platform_settings.get(MAX_TURNS_ENV, env))
        except platform_settings.SettingError as exc:
            raise AgentMessagesConfigError(str(exc)) from None
        if schedule.lower() == OFF:
            return cls(off=True, max_turns_per_hour=turns)
        if not valid_cron(schedule):
            raise AgentMessagesConfigError(
                f"{SCHEDULE_ENV} must be a DBOS cron expression (seconds first) or 'off', not {schedule!r}"
            )
        return cls(schedule=schedule, max_turns_per_hour=turns)


class AuthorizationUnavailable(Exception):
    """Whether the turn may start could not be learnt. `detail` names the step, never a credential or a body."""


def parse_verdict(body: Any) -> tuple[str | None, tuple[str, ...]]:
    """(why not, the person's current roles) from the API's answer; only a complete `allowed: true` allows."""
    try:
        allowed, reason, roles = body["allowed"], body["reason"], body["roles"]
    except (KeyError, TypeError):
        raise AuthorizationUnavailable("the answer is incomplete") from None
    refused = allowed is False and isinstance(reason, str) and bool(reason)
    if not (refused or (allowed is True and reason is None)) or not isinstance(roles, list) or not all(
        isinstance(role, str) for role in roles
    ):
        raise AuthorizationUnavailable("the answer is malformed")
    return reason, tuple(roles)


async def authorize(tenant_id: str, message: str) -> tuple[str | None, tuple[str, ...]]:
    """Ask the API whether the turn this message needs may start now, for its sender's identity."""
    base = os.environ.get(API_URL_ENV, "").strip().rstrip("/")
    secret = os.environ.get("EAP_SECRETS_KEY")
    if not base or not secret:
        raise AuthorizationUnavailable(f"{API_URL_ENV} and EAP_SECRETS_KEY are not both set")
    token = mint_message_token(message_signing_key(secret), tenant_id, message)
    try:
        async with httpx2.AsyncClient(timeout=AUTHORIZATION_TIMEOUT_S, trust_env=False) as client:
            response = await client.post(base + AUTHORIZATION_PATH, headers={"Authorization": f"Bearer {token}"})
        if response.status_code != 200:
            raise AuthorizationUnavailable(f"the API answered {response.status_code}")
        body = response.json()
    except AuthorizationUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - a bad URL, no connection, a timeout, a body that is not JSON
        raise AuthorizationUnavailable(type(exc).__name__) from None
    return parse_verdict(body)


@DBOS.step(name=DELIVER_STEP)
async def deliver_step() -> dict[str, Any]:
    """Expire, wake the idle children that may be woken and return `{"counts", "start"}`."""
    from eap_worker.schedule_tick import _with_workflow_status

    store = AgentMessageStore(get_runtime().engine)
    config = AgentMessagesConfig.from_env()
    counts = {"started": 0, "undeliverable": 0, "deferred": 0, "failed": 0, "escalated": 0}
    counts["undeliverable"] += await asyncio.to_thread(store.expire)
    counts["notices"] = await asyncio.to_thread(store.notify_parents)  # ended children of a parent with no conversation
    wake = await asyncio.to_thread(store.escalate_orphaned)  # questions of a parent that is gone
    counts["escalated"] += len(wake)
    for parent in await asyncio.to_thread(store.waiting_parents):
        try:
            try:
                refusal, roles = await authorize(parent["tenant_id"], parent["message_id"])
            except AuthorizationUnavailable as exc:
                counts["deferred"] += 1  # the question keeps its deadline, then a person is asked
                log.warning("agent message %s not checked (%s); the next tick retries", parent["message_id"], exc)
                continue
            woken = await asyncio.to_thread(
                store.wake_parent, parent["tenant_id"], parent["conversation_id"], message=parent["message_id"],
                refusal=refusal, roles=roles, max_turns_per_hour=config.max_turns_per_hour,
            )
            if woken["outcome"] in counts:
                counts[woken["outcome"]] += 1
            wake += [{"tenant_id": parent["tenant_id"], "run_id": run_id} for run_id in woken["wake"]]
            if woken["outcome"] == "started":
                crash_point("after_agent_message_turn")
        except Exception as exc:  # noqa: BLE001 - one conversation's failure never stops the others
            counts["failed"] += 1
            log_failure(
                log, "agent question not delivered; the next tick retries", exc, code="agent_message",
                tenant_id=parent["tenant_id"],
            )
    for thread in await asyncio.to_thread(store.waiting_threads):
        try:
            try:
                refusal, roles = await authorize(thread["tenant_id"], thread["message_id"])
            except AuthorizationUnavailable as exc:
                counts["deferred"] += 1
                log.warning("agent message %s not checked (%s); the next tick retries", thread["message_id"], exc)
                continue
            outcome = await asyncio.to_thread(
                store.reopen, thread["tenant_id"], thread["child_run_id"], message=thread["message_id"],
                refusal=refusal, roles=roles, max_turns_per_hour=config.max_turns_per_hour,
            )
            if outcome in counts:
                counts[outcome] += 1
            if outcome == "started":
                crash_point("after_agent_message_turn")
        except Exception as exc:  # noqa: BLE001 - one thread's failure never stops the others
            counts["failed"] += 1
            log_failure(
                log, "agent message not delivered; the next tick retries", exc, code="agent_message",
                tenant_id=thread["tenant_id"],
            )
    turns = await asyncio.to_thread(store.unstarted_turns)
    known = await asyncio.to_thread(_with_workflow_status, [turn["run_id"] for turn in turns])
    return {"counts": counts, "start": [turn for turn in turns if turn["run_id"] not in known],
            "wake": [item["run_id"] for item in wake]}


@DBOS.workflow(name=WORKFLOW_NAME)
async def agent_messages_tick(scheduled_at: datetime, context: Any) -> dict[str, int]:
    """The scheduled tick (DBOS passes the tick time and the schedule context)."""
    from eap_worker.workflow import agent_run

    result = await deliver_step()
    for run_id in result.get("wake", []):  # absent from a tick recorded before questions
        await DBOS.send_async(run_id, {"escalated": True}, reply_topic(run_id))
    if result["start"]:
        crash_point("before_agent_message_start")
    for turn in result["start"]:
        await run_queue.start_run(
            agent_run, turn["run_id"], turn["tenant_id"],
            *AgentRunArgs(
                run_id=turn["run_id"], tenant_id=turn["tenant_id"], agent_id=turn["agent_id"],
                version=turn["version"], spec_json=turn["spec_json"], input_text=turn["input"],
            ).positional(),
        )
    counts = result["counts"]
    if any(counts.values()) or result["start"]:
        log.info("agent messages at %s: %s enqueued=%d", scheduled_at.isoformat(), counts, len(result["start"]))
    return counts


def apply_agent_messages_schedule(config: AgentMessagesConfig | None = None) -> str:
    """Register (or replace) the schedule after DBOS.launch(): `applied`, or `removed` for `off`."""
    config = config or AgentMessagesConfig.from_env()
    if config.off:
        DBOS.delete_schedule(SCHEDULE_NAME)
        log.info("agent messages off: schedule removed")
        return "removed"
    DBOS.apply_schedules(
        [{"schedule_name": SCHEDULE_NAME, "workflow_fn": agent_messages_tick, "schedule": config.schedule, "context": {}}]
    )
    log.info("agent messages scheduled: schedule=%s", config.schedule)
    return "applied"


__all__ = [
    "SCHEDULE_NAME",
    "WORKFLOW_NAME",
    "AgentMessagesConfig",
    "AgentMessagesConfigError",
    "AgentQuestionsCapability",
    "AskParentTool",
    "ReplyToChildTool",
    "AuthorizationUnavailable",
    "SendToChildTool",
    "agent_inbox_step",
    "agent_messages_tick",
    "apply_agent_messages_schedule",
    "authorize",
    "deliver_inbox",
    "deliver_step",
    "parse_verdict",
]
