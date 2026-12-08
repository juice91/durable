"""Diagnosing runs: the bounded, masked views of the run list, one run's event log and its log lines that a model reads
(the MCP `run.list`, `run.events` and `run.logs` tools).

Each view goes through the service the HTTP route uses (`RunService`, `LogService`), so tenant scoping and per-resource
access are the routes'. What differs is the size and the masking: a stored value is masked (`services.masking`) BEFORE
it is cut, because cut JSON no longer parses, and every field, page and answer has a cap.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from eap_api.ports import RunLauncher
from eap_api.services.access import Access, AccessBound
from eap_api.services.errors import InvalidInput, Unavailable
from eap_api.services.logs import MAX_RANGE, LogService, LogSource, QuerySlots, UpstreamFailed
from eap_api.services.masking import mask_value
from eap_api.services.runs import RunService
from eap_run_store import EventLog, RunStore

DEFAULT_RUNS = 20
MAX_RUNS = 100
DEFAULT_EVENTS = 50
MAX_EVENTS = 100
DEFAULT_LOG_LINES = 100
MAX_LOG_LINES = 200

FIELD_MAX_CHARS = 4000  # one input, output or data field
ERROR_MAX_CHARS = 1000
LIST_ERROR_CHARS = 160
NAME_MAX_CHARS = 100
LINE_MAX_CHARS = 1000
# A page of events or log lines stops here (measured as the answer is serialised), well under the endpoint's own bound.
PAGE_MAX_BYTES = 128 * 1024

FAILURE_EVENTS = (
    "step_failed", "loop_iteration_failed", "run_failed", "step_rejected", "step_timed_out", "tool_denied",
    "tool_approval_timed_out",
)
_EVENT_STATUS = {
    "run_started": "started", "run_completed": "completed", "run_failed": "failed",
    "step_started": "started", "step_completed": "completed", "step_failed": "failed", "step_waiting": "waiting",
    "step_approved": "approved", "step_rejected": "rejected", "step_timed_out": "timed_out", "step_sleeping": "sleeping",
    "loop_iteration_started": "started", "loop_iteration_completed": "completed", "loop_iteration_failed": "failed",
    "tool_call": "called", "tool_approval_waiting": "waiting", "tool_approved": "approved", "tool_denied": "denied",
    "tool_approval_timed_out": "timed_out",
}
# Events of a step that did not go through: they repeat the input the step was given.
_WITH_INPUT = ("step_failed", "step_rejected", "step_timed_out")
LOG_LOOKBACK = timedelta(minutes=1)
LOG_LOOKAHEAD = timedelta(minutes=5)  # records written after the run's end


def _cut(value: Any, cap: int) -> tuple[Any, bool]:
    """(value, False) when it fits in `cap` characters, else (the start of it or of its JSON text, True). The escaped
    size is bounded too: text outside the BMP is many bytes a character in the answer."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    limit = 6 * cap + 2
    if len(text) <= cap and len(json.dumps(text)) <= limit:
        return value, False
    text = text[:cap]
    while len(json.dumps(text)) > limit:
        text = text[: len(text) * 3 // 4]
    return text, True


class _Shown:
    """Masks and cuts the fields of one answer, and remembers which were cut."""

    def __init__(self) -> None:
        self.cut: list[str] = []

    def put(self, into: dict[str, Any], name: str, value: Any, cap: int = FIELD_MAX_CHARS) -> None:
        if value is None:
            return
        into[name], was_cut = _cut(mask_value(value), cap)
        if was_cut:
            self.cut.append(name)


def _size(value: Any) -> int:
    return len(json.dumps(value, default=str))


def _when(value: str | None, what: str) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise InvalidInput(f"{what} must be an ISO 8601 date or time") from None


def _short_error(error: str | None) -> str | None:
    lines = str(mask_value(error or "")).strip().splitlines()  # the whole error: its first line alone may not parse
    if not lines:
        return None
    text, was_cut = _cut(lines[0], LIST_ERROR_CHARS)
    return text + "…" if was_cut else text


class RunDiagnosticsService(AccessBound):
    def __init__(
        self, db: Session, run_store: RunStore, event_log: EventLog, launcher: RunLauncher, access: Access | None = None
    ) -> None:
        self.db = db
        self.run_store = run_store
        self.event_log = event_log
        self.launcher = launcher
        self._access = access  # None: no caller to check

    def _runs(self) -> RunService:
        return RunService(self.db, self.run_store, self.event_log, self.launcher, self._access)

    def _names(self, tenant_id: str, runs: list[dict[str, Any]]) -> dict[str, str]:
        return self.run_store.target_names(
            tenant_id, [r["agent_id"] for r in runs if r.get("agent_id")],
            [r["workflow_id"] for r in runs if r.get("workflow_id")],
        )

    @staticmethod
    def _summary(run: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
        """What both views say about a run (the `RunService.run_json` shape in, no input, output or error)."""
        name = names.get(str(run.get("workflow_id") or run.get("agent_id"))) or run.get("tool_id")
        out = {
            "run_id": run["run_id"], "kind": run["kind"], "name": None if name is None else _cut(name, NAME_MAX_CHARS)[0],
            "agent_id": run["agent_id"], "workflow_id": run["workflow_id"],
            "version": run["workflow_version"] if run["kind"] == "workflow" else run["version"],
            "status": run["status"], "display_status": run["display_status"],
            "created_at": run["created_at"], "started_at": run["started_at"], "finished_at": run["finished_at"],
        }
        out.update({k: run[k] for k in ("tool_id", "parent_run_id", "parent_step_id", "wake_at") if run.get(k)})
        return out

    def list_runs(
        self,
        tenant_id: str,
        *,
        workflow_id: uuid.UUID | None = None,
        agent_id: uuid.UUID | None = None,
        status: str | None = None,
        kind: str | None = None,
        parent_run_id: uuid.UUID | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        limit: int = DEFAULT_RUNS,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Runs newest first (the `GET /runs` filters), each with its name and the first line of its error."""
        page = self._runs().list_runs(
            tenant_id, limit=max(1, min(limit, MAX_RUNS)), before=cursor, agent_id=agent_id,
            run_status=None if status is None else [status], kind=kind, tool_id=None, workflow_id=workflow_id,
            knowledge_base_id=None, parent_run_id=parent_run_id,
            created_from=_when(created_after, "created_after"), created_to=_when(created_before, "created_before"),
            model=None, provider=None, tags=None, metadata=None, q=None,
        )
        names = self._names(tenant_id, page["items"])
        items = [{**self._summary(r, names), "error": _short_error(r["error"])} for r in page["items"]]
        return {"items": items, "next_cursor": page["next_before"]}

    def events(
        self,
        tenant_id: str,
        run_id: uuid.UUID,
        *,
        cursor: str | None = None,
        limit: int = DEFAULT_EVENTS,
        failures_only: bool = False,
    ) -> dict[str, Any]:
        """The run and a page of its own event log in order; the first page also carries the run's input and output.
        A child run is named by id (`child_run_id`), its events are its own."""
        if cursor is not None and not (cursor.isascii() and cursor.isdigit() and len(cursor) <= 9):
            raise InvalidInput("cursor must be the previous page's next_cursor")
        run = self._runs().read_run_json(tenant_id, run_id)  # NotFound unless the caller may read it
        shown = _Shown()
        head = self._summary(run, self._names(tenant_id, [run]))
        shown.put(head, "error", run["error"], ERROR_MAX_CHARS)
        shown.put(head, "failure", run.get("failure"))
        if cursor is None:
            shown.put(head, "input", run["input"])
            shown.put(head, "output", run["output"])

        limit = max(1, min(limit, MAX_EVENTS))
        rows = self.event_log.page_events(
            tenant_id, run_id, after_seq=-1 if cursor is None else int(cursor), limit=limit + 1,
            types=FAILURE_EVENTS if failures_only else None,
        )
        # A step's later events get its kind, start and child run from its `started` event, which may be on an
        # earlier page (or filtered out).
        started_key = {
            key: key.rsplit(":", 1)[0] + ":started"
            for key, event in rows[:limit]
            if event.type.startswith("step_") and event.type != "step_started"
        }
        started = self.event_log.read_outputs(tenant_id, run_id, list(started_key.values()))

        events: list[dict[str, Any]] = []
        child_ids: dict[str, None] = {}
        cut = bool(shown.cut)
        room = PAGE_MAX_BYTES - _size(head)
        for key, event in rows[:limit]:
            entry, entry_cut = self._event(event, started.get(started_key.get(key, "")))
            room -= _size(entry)
            if room < 0 and events:
                break
            events.append(entry)
            cut = cut or entry_cut
            if entry.get("child_run_id"):
                child_ids[entry["child_run_id"]] = None
        more = len(rows) > len(events)
        return {
            "run": head, "events": events, "child_run_ids": list(child_ids),
            "next_cursor": str(events[-1]["seq"]) if more else None, "truncated": cut,
        }

    @staticmethod
    def _event(event: Any, started: Any) -> tuple[dict[str, Any], bool]:
        data = dict(event.data or {})
        begun = dict(started.data or {}) if started is not None else {}
        shown = _Shown()
        entry: dict[str, Any] = {"seq": event.seq, "type": event.type, "at": event.ts.isoformat()}
        status = data.pop("status", None) or _EVENT_STATUS.get(event.type)
        if status is not None:
            entry["status"] = status
        for name in ("step_id", "step_type", "scope", "tool_name", "error_code", "child_run_id"):
            value = data.pop(name, None) or begun.get(name)
            if value is not None:
                shown.put(entry, name, value, ERROR_MAX_CHARS)
        if started is not None:
            entry["started_at"] = started.ts.isoformat()
        shown.put(entry, "error", data.pop("error", None), ERROR_MAX_CHARS)

        given = data.pop("input", None)
        if given is None:
            given = data.pop("args", None)
        if given is None and event.type in _WITH_INPUT:
            given = begun.get("input")
        shown.put(entry, "input", given)
        result = data.pop("output", None)
        if event.type == "tool_result":
            result = data.pop("content", result)
        elif event.type == "model_message":
            data.pop("message", None)  # the whole response again: its text is below, its tool calls are events
            result = data.pop("text", result)
        shown.put(entry, "output", result)
        if data:
            shown.put(entry, "data", data)
        if shown.cut:
            entry["truncated"] = shown.cut
        return entry, bool(shown.cut)

    def logs(
        self,
        tenant_id: str,
        run_id: uuid.UUID,
        *,
        source: LogSource | None,
        slots: QuerySlots,
        level: str | None = None,
        limit: int = DEFAULT_LOG_LINES,
        oldest_first: bool = False,
    ) -> dict[str, Any]:
        """The API's and worker's log lines of one run (`GET /logs?run_id=`), over the time it ran: at most 7 days,
        the latest ones of a longer run."""
        run = self._runs().require_run(tenant_id, run_id)
        finished = run.get("finished_at")
        end = None if finished is None else finished + LOG_LOOKAHEAD
        start = max(run["created_at"] - LOG_LOOKBACK, (end or datetime.now(UTC)) - MAX_RANGE)
        search = LogService(self.run_store, self.db, self._access)
        try:
            found = search.search(
                tenant_id, source=source, slots=slots, run_id=run_id, agent_id=None, q=None, level=level,
                from_=start, to=end, limit=max(1, min(limit, MAX_LOG_LINES)), oldest_first=oldest_first,
            )
        except UpstreamFailed as exc:
            raise Unavailable(str(exc)) from None

        lines: list[dict[str, Any]] = []
        cut = False
        room = PAGE_MAX_BYTES
        for item in found["items"]:
            message, was_cut = _cut(mask_value(item["message"]), LINE_MAX_CHARS)
            line = {"at": item["ts"], "level": item["level"], "service": item["service"], "message": message}
            room -= _size(line)
            if room < 0:
                break
            lines.append(line)
            cut = cut or was_cut
        return {
            "run_id": str(run_id), "lines": lines, "from": found["from"], "to": found["to"],
            # True: there may be further lines in the window (narrow with `level`, or read from the other end).
            "more": len(lines) < len(found["items"]) or len(found["items"]) == found["limit"],
            "truncated": cut,
        }
