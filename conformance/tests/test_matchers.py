"""Story matcher, run invariants and subset match on canned events (no build needed)."""

from __future__ import annotations

from pathlib import Path

import pytest

from conformance_runner.cases import load_event_types
from conformance_runner.matchers import (
    SseFrame,
    check_ends_once,
    check_event_integrity,
    check_sse_replay,
    match_story,
    subset_match,
)

EVENT_TYPES = load_event_types(Path(__file__).resolve().parents[1] / "event-types.yaml")


def ev(seq, type_, **data):
    return {"seq": seq, "type": type_, "data": data}


def run_events():
    return [
        ev(0, "run_started"),
        ev(1, "step_started", step_id="act"),
        ev(2, "step_completed", step_id="act"),
        ev(3, "run_completed"),
    ]


def test_story_matches_with_ellipsis_and_step_id():
    events = run_events()
    match_story(events, ["run_started", "step_started:act", "step_completed:act", "run_completed"])
    match_story(events, ["run_started", "...", "run_completed"])
    match_story(events, ["..."])
    match_story(events, ["run_started", "...", "step_completed:act", "..."])


def test_story_mismatch_shows_both_lists():
    with pytest.raises(AssertionError) as err:
        match_story(run_events(), ["run_started", "step_started:other", "...", "run_completed"])
    message = str(err.value)
    assert "step_started:other" in message  # expected
    assert "step_started:act" in message  # actual
    assert "run_completed" in message


def test_story_without_ellipsis_must_cover_every_event():
    with pytest.raises(AssertionError):
        match_story(run_events(), ["run_started", "step_started:act"])


def test_integrity_ok():
    check_event_integrity(run_events())


def test_integrity_gap():
    events = [ev(0, "run_started"), ev(1, "step_started"), ev(3, "run_completed")]
    with pytest.raises(AssertionError) as err:
        check_event_integrity(events)
    assert "2" in str(err.value)


def test_integrity_repeat():
    events = [ev(0, "run_started"), ev(1, "step_started"), ev(1, "step_started")]
    with pytest.raises(AssertionError) as err:
        check_event_integrity(events)
    assert "1" in str(err.value)


def test_ends_once_ok():
    check_ends_once(run_events(), EVENT_TYPES)


def test_ends_once_two_terminals_fails():
    events = run_events() + [ev(4, "run_failed")]
    with pytest.raises(AssertionError) as err:
        check_ends_once(events, EVENT_TYPES)
    assert "run_completed" in str(err.value) and "run_failed" in str(err.value)


def test_ends_once_without_terminal_fails():
    with pytest.raises(AssertionError):
        check_ends_once(run_events()[:2], EVENT_TYPES)


def test_ends_once_allows_post_end_types():
    assert "embedding" in EVENT_TYPES.post_end
    check_ends_once(run_events() + [ev(4, "embedding", model_id="m")], EVENT_TYPES)


def test_ends_once_rejects_other_types_after_end():
    with pytest.raises(AssertionError) as err:
        check_ends_once(run_events() + [ev(4, "step_started", step_id="late")], EVENT_TYPES)
    assert "step_started" in str(err.value)


def frames(events, *, drop=None, id_offset=0):
    out = [SseFrame(id=None, event="status", data={})]  # a status frame carries no id: ignored
    for e in events:
        if e["seq"] == drop:
            continue
        out.append(SseFrame(id=e["seq"] + id_offset, event="run_event", data={"seq": e["seq"], "type": e["type"], "data": e["data"]}))
    return out


def test_sse_replay_ok():
    stored = run_events()
    check_sse_replay(stored, {-1: frames(stored), 1: frames(stored[2:]), 3: []})


def test_sse_replay_missing_frame():
    stored = run_events()
    with pytest.raises(AssertionError) as err:
        check_sse_replay(stored, {-1: frames(stored, drop=2)})
    assert "after" in str(err.value) and "2" in str(err.value)


def test_sse_replay_id_not_seq():
    stored = run_events()
    with pytest.raises(AssertionError) as err:
        check_sse_replay(stored, {-1: frames(stored, id_offset=1)})
    assert "id" in str(err.value)


def test_sse_replay_event_name_must_be_run_event():
    stored = run_events()
    bad = frames(stored)
    bad[2] = SseFrame(id=1, event="message", data=bad[2].data)
    with pytest.raises(AssertionError):
        check_sse_replay(stored, {-1: bad})


def test_sse_replay_payload_type_must_match():
    stored = run_events()
    bad = frames(stored)
    bad[2] = SseFrame(id=1, event="run_event", data={"seq": 1, "type": "step_failed", "data": {}})
    with pytest.raises(AssertionError) as err:
        check_sse_replay(stored, {-1: bad})
    assert "step_failed" in str(err.value)


def test_subset_match_nested_and_list_length():
    actual = {"status": "completed", "usage": {"in": 3, "out": 4}, "tags": [1, 2]}
    subset_match(actual, {"status": "completed", "usage": {"in": 3}})
    subset_match(actual, {"tags": [1, 2]})
    with pytest.raises(AssertionError) as err:
        subset_match(actual, {"usage": {"in": 9}})
    assert "usage.in" in str(err.value)
    with pytest.raises(AssertionError):
        subset_match(actual, {"tags": [1]})  # same length required
    with pytest.raises(AssertionError) as err:
        subset_match(actual, {"missing": 1})
    assert "missing" in str(err.value)
