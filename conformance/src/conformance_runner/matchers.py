"""Story matcher, the run invariants and the subset match.

Events are what a client sees: `{"seq", "type", "data"}` (the internal event key is never sent). Every check returns
None and raises AssertionError with a readable diff.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from conformance_runner.cases import EventTypes

TERMINAL_TYPES = ("run_completed", "run_failed")


# The native stream names every durable event frame `run_event`; the payload is `{seq, type, data, ts}`.
SSE_EVENT_NAME = "run_event"


@dataclass
class SseFrame:
    id: int | None
    event: str
    data: dict[str, Any] = field(default_factory=dict)  # the frame's JSON payload


def describe(event: dict[str, Any]) -> str:
    step = (event.get("data") or {}).get("step_id")
    return f"{event['type']}:{step}" if step else str(event["type"])


def _item_matches(item: str, event: dict[str, Any]) -> bool:
    kind, _, step_id = item.partition(":")
    if event["type"] != kind:
        return False
    return not step_id or (event.get("data") or {}).get("step_id") == step_id


def match_story(events: list[dict[str, Any]], story: list[str]) -> None:
    """`story` items are `type`, `type:step_id` or `...` (any number of events, zero included).
    Without `...` the story must account for every event."""
    n, m = len(events), len(story)
    # reachable[i][j]: story[:j] can match events[:i]
    reachable = [[False] * (m + 1) for _ in range(n + 1)]
    reachable[0][0] = True
    for i in range(n + 1):
        for j in range(m + 1):
            if not reachable[i][j]:
                continue
            if j < m and story[j] == "...":
                reachable[i][j + 1] = True  # the ellipsis matches nothing
                if i < n:
                    reachable[i + 1][j] = True  # ... or one more event
            elif i < n and j < m and _item_matches(story[j], events[i]):
                reachable[i + 1][j + 1] = True
    if not reachable[n][m]:
        raise AssertionError(
            "the events do not match the story\n"
            f"  expected: {story}\n"
            f"  actual:   {[describe(e) for e in events]}"
        )


def check_event_integrity(events: list[dict[str, Any]]) -> None:
    """seq is 0..n-1 in order: no gap and no repeat."""
    for index, event in enumerate(events):
        if event["seq"] != index:
            seqs = [e["seq"] for e in events]
            kind = "repeat" if event["seq"] < index else "gap"
            raise AssertionError(
                f"event_integrity: {kind} at position {index}: expected seq {index}, got {event['seq']}\n"
                f"  seqs: {seqs}"
            )


def check_ends_once(events: list[dict[str, Any]], event_types: EventTypes) -> None:
    """Exactly one run_completed or run_failed; after it only the post-end types."""
    ends = [e for e in events if e["type"] in TERMINAL_TYPES]
    if len(ends) != 1:
        raise AssertionError(
            f"ends_once: expected exactly one of {TERMINAL_TYPES}, found {len(ends)}: "
            f"{[(e['seq'], e['type']) for e in ends]}\n  events: {[describe(e) for e in events]}"
        )
    end_seq = ends[0]["seq"]
    for event in events:
        if event["seq"] > end_seq and event["type"] not in event_types.post_end:
            raise AssertionError(
                f"ends_once: {event['type']} (seq {event['seq']}) came after {ends[0]['type']} (seq {end_seq}); "
                f"only {sorted(event_types.post_end)} may follow the end"
            )


def check_sse_replay(stored: list[dict[str, Any]], frames_by_after: dict[int, list[SseFrame]]) -> None:
    """For each `after`, the frames that carry an id are the stored events with seq > after, in order,
    with id == seq, the SSE event name `run_event` and a payload whose `seq` and `type` are the event's.
    Frames without an id (status, deltas, heartbeats) are ignored."""
    for after, frames in sorted(frames_by_after.items()):
        expected = [e for e in stored if e["seq"] > after]
        got = [f for f in frames if f.id is not None]
        expected_ids = [e["seq"] for e in expected]
        got_ids = [f.id for f in got]
        if got_ids != expected_ids:
            raise AssertionError(
                f"sse_replay: after {after}: frame ids differ from the stored seqs\n"
                f"  stored: {expected_ids}\n  frames: {got_ids}"
            )
        for event, frame in zip(expected, got, strict=True):
            if frame.id != event["seq"]:
                raise AssertionError(f"sse_replay: after {after}: frame id {frame.id} is not the event's seq {event['seq']}")
            if frame.event != SSE_EVENT_NAME:
                raise AssertionError(
                    f"sse_replay: after {after}: frame {frame.id} is named {frame.event!r}, expected {SSE_EVENT_NAME!r}"
                )
            payload = frame.data or {}
            if payload.get("seq") != event["seq"] or payload.get("type") != event["type"]:
                raise AssertionError(
                    f"sse_replay: after {after}: frame {frame.id} carries seq={payload.get('seq')!r} type={payload.get('type')!r}, "
                    f"the stored event is seq={event['seq']} type={event['type']!r}"
                )


def subset_match(actual: Any, expected: Any, path: str = "") -> None:
    """Every key of `expected` is present and equal in `actual`, recursively; a list matches element by element
    and has the same length."""
    where = path or "<root>"
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            raise AssertionError(f"{where}: expected a mapping, got {actual!r}")
        for key, value in expected.items():
            child = f"{path}.{key}" if path else str(key)
            if key not in actual:
                raise AssertionError(f"{child}: missing (actual keys: {sorted(actual)})")
            subset_match(actual[key], value, child)
    elif isinstance(expected, list):
        if not isinstance(actual, list):
            raise AssertionError(f"{where}: expected a list, got {actual!r}")
        if len(actual) != len(expected):
            raise AssertionError(f"{where}: expected {len(expected)} items, got {len(actual)}: {actual!r}")
        for index, (a, e) in enumerate(zip(actual, expected, strict=True)):
            subset_match(a, e, f"{path}[{index}]")
    elif actual != expected:
        raise AssertionError(f"{where}: expected {expected!r}, got {actual!r}")
