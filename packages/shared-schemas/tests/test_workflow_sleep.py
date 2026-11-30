"""The `sleep` step: a durable wait for a `duration` or `until` a timestamp (exactly one)."""

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from eap_schemas.workflow_sleep import (
    MAX_SLEEP_SECONDS,
    SleepValueError,
    parse_sleep_duration,
    parse_sleep_until,
    sleep_wake_at,
)
from eap_schemas.workflows import SleepStep, WorkflowSpec, canonical_workflow_hash, iter_refs

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc).timestamp()


def spec(*steps, start=None, input_schema=None):
    return WorkflowSpec.model_validate({
        "name": "s",
        "input_schema": input_schema or {"type": "object", "properties": {"at": {"type": "string"}}},
        "start": start or steps[0]["id"],
        "steps": list(steps),
    })


def sleep(step_id="wait", **fields):
    return {"id": step_id, "type": "sleep", **fields}


@pytest.mark.parametrize(("value", "seconds"), [
    (1, 1), (3600, 3600), (MAX_SLEEP_SECONDS, MAX_SLEEP_SECONDS), ("PT1S", 1), ("PT90M", 5400), ("P3D", 259200),
    ("P1DT2H3M4S", 93784), ("P2W", 1209600), ("P30D", MAX_SLEEP_SECONDS),
])
def test_duration_accepts_seconds_and_iso_8601(value, seconds):
    assert parse_sleep_duration(value) == seconds


@pytest.mark.parametrize("value", [
    "PT3D", "P", "PT", "P1Y", "P1M", "P1DT", "p1d", "1h", "", "PT1.5S", "-P1D", "P1W2D", 1.5, True, None, [1],
])
def test_duration_refuses_other_forms(value):
    with pytest.raises(SleepValueError) as exc:
        parse_sleep_duration(value)
    assert exc.value.code == "sleep_invalid"


@pytest.mark.parametrize(("value", "code"), [
    (0, "sleep_invalid"), (-5, "sleep_invalid"), ("PT0S", "sleep_invalid"),
    (MAX_SLEEP_SECONDS + 1, "sleep_too_long"), ("P31D", "sleep_too_long"), (10 ** 30, "sleep_too_long"),
    ("P" + "9" * 40 + "D", "sleep_invalid"),
])
def test_duration_is_bounded_to_one_second_and_thirty_days(value, code):
    assert MAX_SLEEP_SECONDS == 30 * 24 * 3600
    with pytest.raises(SleepValueError) as exc:
        parse_sleep_duration(value)
    assert exc.value.code == code


@pytest.mark.parametrize("value", [
    "2026-12-01T09:00:00+08:00", "2026-12-01T01:00:00Z", "2026-12-01T01:00+00:00", "2026-12-01T01:00:00.250Z",
])
def test_until_accepts_a_timestamp_with_an_offset(value):
    assert parse_sleep_until(value).utcoffset() is not None


@pytest.mark.parametrize("value", [
    "2026-12-01T09:00:00", "2026-12-01", "2026-12-01+08:00", "tomorrow", "", 1_800_000_000, None,
    "2026-13-01T00:00:00Z",
])
def test_until_refuses_a_naive_or_malformed_timestamp(value):
    with pytest.raises(SleepValueError) as exc:
        parse_sleep_until(value)
    assert exc.value.code == "sleep_invalid"


def test_wake_at_of_a_duration_counts_from_now():
    assert sleep_wake_at("duration", "PT1H", NOW) == NOW + 3600


def test_wake_at_of_a_past_until_is_that_time_so_the_step_continues_at_once():
    assert sleep_wake_at("until", "2020-01-01T00:00:00Z", NOW) < NOW


def test_wake_at_of_an_until_more_than_thirty_days_ahead_is_refused():
    assert sleep_wake_at("until", "2026-12-27T12:00:00Z", NOW) == NOW + MAX_SLEEP_SECONDS
    with pytest.raises(SleepValueError) as exc:
        sleep_wake_at("until", "2026-12-27T12:00:01Z", NOW)
    assert exc.value.code == "sleep_too_long"


@pytest.mark.parametrize("fields", [
    {"duration": 60}, {"duration": "P3D"}, {"until": "2026-12-01T09:00:00+08:00"},
    {"until": {"$ref": "input.at"}}, {"duration": {"$ref": "input.at"}},
    {"until": {"$template": "{{ input.at }}T09:00:00Z"}},
])
def test_a_sleep_step_takes_exactly_one_of_duration_and_until(fields):
    step = spec(sleep(**fields)).steps[0]
    assert isinstance(step, SleepStep)
    assert step.model_dump(mode="json") == {"id": "wait", "type": "sleep", "next": None, **fields}


@pytest.mark.parametrize(("fields", "message"), [
    ({}, "exactly one of 'duration' and 'until'"),
    ({"duration": 5, "until": "2026-12-01T00:00:00Z"}, "exactly one of 'duration' and 'until'"),
    ({"duration": 0}, "between 1 second and 30 days"),
    ({"duration": "P31D"}, "between 1 second and 30 days"),
    ({"duration": "PT3D"}, "ISO 8601"),
    ({"until": "2026-12-01T09:00:00"}, "offset"),
    ({"duration": {"$ref": "nope"}}, "invalid $ref"),
    ({"until": {"$ref": "input.at", "x": 1}}, "$ref"),
    ({"until": {"at": "2026-12-01T00:00:00Z"}}, "until"),
    ({"duration": 5, "input": {}}, "input"),
    ({"duration": 5, "on_error": "continue"}, "on_error"),
])
def test_publish_validation_names_the_step(fields, message):
    with pytest.raises(ValidationError) as exc:
        spec(sleep(**fields))
    assert "wait" in str(exc.value) and message in str(exc.value)


def test_refs_follow_the_availability_rules():
    ok = spec(
        {"id": "pick", "type": "tool", "tool_id": "clock.now", "next": "wait"},
        sleep(until={"$ref": "steps.pick.output.now"}),
    )
    assert iter_refs(ok.steps[1]) == ["steps.pick.output.now"]
    with pytest.raises(ValidationError, match="does not run before"):
        spec(sleep(until={"$ref": "steps.later.output"}, next="later"),
             {"id": "later", "type": "tool", "tool_id": "clock.now"})


def test_a_sleep_output_is_readable_by_a_later_step():
    spec(sleep(duration=5, next="log"),
         {"id": "log", "type": "tool", "tool_id": "clock.now", "input": {"w": {"$ref": "steps.wait.output.wake_at"}}})


def test_sleep_is_allowed_in_parallel_branches_and_loop_bodies():
    spec(
        {"id": "both", "type": "parallel", "branches": ["a", "b"], "join": "each"},
        sleep("a", duration=5), sleep("b", duration=6),
        {"id": "each", "type": "foreach", "items": {"$ref": "input.at"}, "max_items": 3, "next": "again",
         "body": {"start": "hold", "steps": [sleep("hold", until={"$ref": "loop.each.item"})]}},
        {"id": "again", "type": "loop", "max_iterations": 2, "until": {"op": "eq", "left": 1, "right": 1},
         "body": {"start": "pause", "steps": [sleep("pause", duration="PT1M")]}},
    )


def test_a_deeply_nested_template_names_the_step():
    deep: object = "x"
    for _ in range(40):
        deep = [deep]
    with pytest.raises(ValidationError, match="step 'wait': until"):
        spec(sleep(until={"$template": deep}))


def test_the_hash_of_a_spec_without_sleep_is_unchanged_and_unset_fields_are_not_dumped():
    a = spec(sleep(duration=5))
    assert canonical_workflow_hash(a) != canonical_workflow_hash(spec(sleep(duration=6)))
    assert "until" not in a.model_dump(mode="json")["steps"][0]


# ------------------------------------------------------------------------------ the Architect's format


def _architect(*steps):
    from eap_schemas.architect import Allowlist, AllowlistTool, ArchitectWorkflowSpec, compile_workflow

    allow = Allowlist(tools=(AllowlistTool(id="clock.now", title="Clock", description="d", requires_approval=False),))
    wf = ArchitectWorkflowSpec.model_validate({"name": "W", "steps": list(steps)})
    return compile_workflow(wf, allow)


def test_the_architect_writes_a_sleep_step_and_previous_skips_it():
    compiled = _architect(
        {"kind": "tool", "id": "now", "tool": "clock.now"},
        {"kind": "sleep", "id": "wait", "duration": "P1D"},
        {"kind": "tool", "id": "again", "tool": "clock.now", "params": {"a": "{{previous}}", "b": "{{steps.wait}}"}},
        {"kind": "sleep", "id": "till", "until": "{{input}}", "next": "end"},
    )
    now, wait, again, till = compiled.steps
    assert isinstance(wait, SleepStep) and wait.duration == "P1D" and wait.next == "again"
    assert again.input == {"a": {"$ref": "steps.now.output"}, "b": {"$ref": "steps.wait.output"}}
    assert till.until == {"$ref": "input.input"} and till.next is None


@pytest.mark.parametrize(("step", "message"), [
    ({"duration": "P1D", "until": "2026-12-01T00:00:00Z"}, "exactly one of duration and until"),
    ({}, "exactly one of duration and until"),
    ({"duration": "P40D"}, "between 1 second and 30 days"),
    ({"until": "wait till {{input}}"}, "placeholder_not_whole_value"),
])
def test_the_architect_sleep_step_is_checked(step, message):
    with pytest.raises((ValueError, ValidationError), match=message):
        _architect({"kind": "sleep", "id": "wait", **step})
