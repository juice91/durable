"""Long deadlines on waiting steps (`timeout` / `deadline` / `timeout_hours`), `on_timeout`, reminders and the
workflow's own `limits.max_run_duration`."""

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from eap_schemas.workflow_deadlines import (
    MAX_RUN_DURATION_SECONDS,
    MAX_WAIT_SECONDS,
    WaitValueError,
    default_run_allowance,
    parse_run_duration,
    parse_timeout,
    wait_deadline,
)
from eap_schemas.workflows import WorkflowSpec, canonical_workflow_hash, iter_refs, step_targets

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc).timestamp()
DAY = 86400
FORM = {"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]}


def spec(*steps, start=None, limits=None):
    data = {
        "name": "s",
        "input_schema": {"type": "object", "properties": {"at": {"type": "string"}}},
        "start": start or steps[0]["id"],
        "steps": list(steps),
    }
    if limits is not None:
        data["limits"] = limits
    return WorkflowSpec.model_validate(data)


def approval(step_id="gate", **fields):
    if not {"timeout", "timeout_hours", "deadline"} & set(fields):
        fields["timeout"] = "P3D"
    return {"id": step_id, "type": "approval", "prompt": "ok?", **fields}


def form(step_id="ask", **fields):
    if not {"timeout", "timeout_hours", "deadline"} & set(fields):
        fields["timeout"] = "P3D"
    return {"id": step_id, "type": "input", "prompt": "how much?", "resume_schema": FORM, **fields}


def done(step_id="done"):
    return {"id": step_id, "type": "tool", "tool_id": "clock.now", "input": {}}


def refused(match, *steps, **kwargs):
    with pytest.raises(ValidationError, match=match):
        spec(*steps, **kwargs)


# ------------------------------------------------------------------ the values


def test_the_longest_wait_is_ninety_days_and_the_longest_run_a_year():
    assert MAX_WAIT_SECONDS == 90 * DAY
    assert MAX_RUN_DURATION_SECONDS == 365 * DAY


@pytest.mark.parametrize(("value", "seconds"), [
    (1, 1), ("PT90M", 5400), ("P3D", 3 * DAY), ("P12W", 84 * DAY), ("P90D", MAX_WAIT_SECONDS),
    (MAX_WAIT_SECONDS, MAX_WAIT_SECONDS),
])
def test_a_timeout_is_seconds_or_an_iso_8601_duration(value, seconds):
    assert parse_timeout(value) == seconds


@pytest.mark.parametrize(("value", "code"), [
    (0, "timeout_invalid"), ("P1M", "timeout_invalid"), ("soon", "timeout_invalid"), (True, "timeout_invalid"),
    (1.5, "timeout_invalid"), (None, "timeout_invalid"), ("P91D", "timeout_too_long"),
    (MAX_WAIT_SECONDS + 1, "timeout_too_long"),
])
def test_a_bad_timeout_is_refused_without_repeating_the_value(value, code):
    with pytest.raises(WaitValueError) as exc:
        parse_timeout(value)
    assert exc.value.code == code
    assert "soon" not in str(exc.value)


def test_a_run_duration_may_be_longer_than_a_wait():
    assert parse_run_duration("P365D") == MAX_RUN_DURATION_SECONDS
    with pytest.raises(WaitValueError):
        parse_run_duration("P366D")
    with pytest.raises(WaitValueError):
        parse_run_duration(0)


def test_the_deadline_of_a_timeout_counts_from_now():
    assert wait_deadline("timeout", "P3D", NOW) == NOW + 3 * DAY


def test_an_absolute_deadline_needs_an_offset_and_at_most_ninety_days_ahead():
    assert wait_deadline("deadline", "2026-12-01T09:00:00+08:00", NOW) == datetime.fromisoformat(
        "2026-12-01T01:00:00+00:00").timestamp()
    assert wait_deadline("deadline", "2020-01-01T00:00:00Z", NOW) < NOW  # past: it times out at once
    for value, code in [("2026-12-01T09:00:00", "timeout_invalid"), ("2027-06-01T00:00:00Z", "timeout_too_long"),
                        (None, "timeout_invalid")]:
        with pytest.raises(WaitValueError) as exc:
            wait_deadline("deadline", value, NOW)
        assert exc.value.code == code


# ------------------------------------------------------------------ the steps


def test_a_timeout_hours_step_keeps_its_json_and_hash():
    old = spec({"id": "gate", "type": "approval", "prompt": "ok?", "timeout_hours": 24, "next": None})
    assert old.model_dump(mode="json")["steps"][0] == {
        "id": "gate", "type": "approval", "prompt": "ok?", "timeout_hours": 24, "next": None,
    }
    explicit = spec({"id": "gate", "type": "approval", "prompt": "ok?", "timeout_hours": 24, "on_timeout": "fail"})
    assert canonical_workflow_hash(explicit) == canonical_workflow_hash(old)


@pytest.mark.parametrize("fields", [
    {"timeout": "P90D"}, {"timeout": 60}, {"deadline": "2026-12-01T09:00:00Z"}, {"deadline": {"$ref": "input.at"}},
    {"timeout": {"$ref": "input.at"}}, {"timeout_hours": 168},
])
@pytest.mark.parametrize("make", [approval, form])
def test_waiting_steps_take_a_timeout_or_a_deadline(make, fields):
    step = spec(make(**fields)).steps[0]
    assert step.model_dump(mode="json", exclude_none=True)[next(iter(fields))] == next(iter(fields.values()))


@pytest.mark.parametrize("make", [approval, form])
def test_a_wait_needs_exactly_one_way_to_end(make):
    bare = {k: v for k, v in make().items() if k != "timeout"}
    refused("exactly one of 'timeout_hours', 'timeout' and 'deadline'", bare)
    refused("exactly one of", make(timeout="P1D", timeout_hours=2))
    refused("exactly one of", make(timeout="P1D", deadline="2026-12-01T00:00:00Z"))


@pytest.mark.parametrize("fields", [{"timeout": "P91D"}, {"timeout": "x"}, {"deadline": "2026-12-01T00:00:00"},
                                    {"timeout": {"days": 3}}])
def test_a_bad_literal_is_refused_at_publish(fields):
    refused("step 'gate'", approval(**fields))


def test_a_deadline_ref_is_checked_like_any_ref():
    assert iter_refs(spec(approval(deadline={"$ref": "input.at"})).steps[0]) == ["input.at"]
    refused("unknown step 'nope'", approval(deadline={"$ref": "steps.nope.output"}))


# ------------------------------------------------------------------ on_timeout


def test_continue_names_the_step_to_jump_to_and_that_is_a_graph_edge():
    built = spec(approval(on_timeout="continue", timeout_next="escalate"), done("escalate"))
    assert step_targets(built.steps[0]) == ["escalate"]
    refused("timeout target 'nowhere' does not exist", approval(on_timeout="continue", timeout_next="nowhere"))
    refused("cycle", approval(next="back", timeout_hours=1),
            {**approval("back", on_timeout="continue", timeout_next="gate")})


def test_continue_needs_timeout_next_and_only_continue_takes_it():
    refused("timeout_next", approval(on_timeout="continue"))
    refused("timeout_next", approval(timeout_next="done", next="done"), done())


def test_a_step_reached_only_on_timeout_may_not_read_what_only_the_normal_path_runs():
    refused(
        "does not run before",
        approval(next="work", on_timeout="continue", timeout_next="late"),
        {**done("work"), "next": "late"},
        {"id": "late", "type": "tool", "tool_id": "clock.now", "input": {"a": {"$ref": "steps.work.output"}}},
    )
    spec(
        approval(next="late", on_timeout="continue", timeout_next="late"),
        {"id": "late", "type": "tool", "tool_id": "clock.now", "input": {"a": {"$ref": "steps.gate.output"}}},
    )


def test_approval_takes_approve_and_reject_and_input_takes_default():
    for action in ("approve", "reject"):
        assert spec(approval(on_timeout=action)).steps[0].on_timeout == action
        refused("on_timeout", form(on_timeout=action))
    assert spec(form(on_timeout="default", default_data={"amount": 3})).steps[0].default_data == {"amount": 3}
    refused("on_timeout", approval(on_timeout="default"))


def test_default_data_must_satisfy_the_resume_schema():
    refused("default_data does not satisfy resume_schema", form(on_timeout="default", default_data={"amount": "x"}))
    refused("default_data", form(on_timeout="default"))
    refused("default_data", form(default_data={"amount": 1}))
    refused(r"\$ref", form(on_timeout="default", default_data={"amount": {"$ref": "input.at"}}))


def test_default_data_errors_never_repeat_the_value():
    with pytest.raises(ValidationError) as exc:
        spec(form(on_timeout="default", default_data={"amount": "hunter2-value"}))
    assert "does not satisfy" in str(exc.value)
    assert "hunter2-value" not in exc.value.errors()[0]["msg"]


def test_a_branch_of_a_parallel_may_continue_on_timeout_inside_the_branch():
    spec(
        {"id": "fan", "type": "parallel", "branches": ["gate", "side"], "join": "end"},
        approval(next="end", on_timeout="continue", timeout_next="late"),
        {**done("late"), "next": "end"},
        {**done("side"), "next": "end"},
        done("end"),
    )
    refused(
        "jumps past the join",
        {"id": "fan", "type": "parallel", "branches": ["gate", "side"], "join": "end"},
        approval(next="end", on_timeout="continue", timeout_next="after"),
        {**done("side"), "next": "end"},
        {**done("end"), "next": "after"},
        done("after"),
    )


# ------------------------------------------------------------------ reminders


@pytest.mark.parametrize("make", [approval, form])
def test_remind_before_is_a_duration_shorter_than_a_literal_timeout(make):
    assert spec(make(timeout="P3D", remind_before="P1D")).steps[0].remind_before == "P1D"
    refused("remind_before must be shorter than the timeout", make(timeout="P1D", remind_before="P1D"))
    refused("remind_before must be shorter than the timeout", make(timeout_hours=1, remind_before="PT2H"))
    refused("remind_before", make(remind_before="x"))
    refused("remind_before", make(remind_before={"$ref": "input.at"}))
    spec(make(deadline="2026-12-01T00:00:00Z", remind_before="P1D"))


# ------------------------------------------------------------------ a sub-workflow step


CHILD = "7f0c2a1e-3b5d-4a8e-9c11-2d6f0e4b9a57"


def call(step_id="sub", **fields):
    return {"id": step_id, "type": "workflow", "workflow_id": CHILD, **fields}


def test_a_workflow_step_without_a_deadline_keeps_its_json():
    assert spec(call()).model_dump(mode="json")["steps"][0] == {
        "id": "sub", "next": None, "input": {}, "type": "workflow", "workflow_id": CHILD, "version": None,
    }


def test_a_workflow_step_may_set_a_timeout_or_a_deadline_and_what_happens_then():
    built = spec(call(timeout="P90D", on_timeout="continue", timeout_next="late"), done("late"))
    assert step_targets(built.steps[0]) == ["late"]
    ref = spec(call(deadline={"$ref": "input.at"})).steps[0]
    assert iter_refs(ref) == ["input.at"]
    refused("at most one of 'timeout' and 'deadline'", call(timeout=1, deadline="2026-12-01T00:00:00Z"))
    refused("needs a 'timeout' or a 'deadline'", call(on_timeout="continue", timeout_next="late"), done("late"))
    refused("timeout_next", call(timeout=1, on_timeout="continue"))
    refused("on_timeout", call(timeout=1, on_timeout="approve"))
    refused("at most 90 days", call(timeout="P91D"))
    refused("timeout_hours", call(timeout_hours=1))


def test_a_workflow_steps_own_timeout_counts_toward_the_default_run_deadline():
    dumped = spec(call(timeout="P60D")).model_dump(mode="json")
    assert default_run_allowance(dumped, hour_seconds=3600.0) == 60 * DAY
    assert default_run_allowance(spec(call()).model_dump(mode="json"), hour_seconds=3600.0) == 0


# ------------------------------------------------------------------ the run deadline


def test_a_workflow_sets_its_own_run_deadline():
    built = spec(done(), limits={"max_run_duration": "P60D"})
    assert built.limits.max_run_duration == "P60D"
    assert built.model_dump(mode="json")["limits"] == {"max_run_duration": "P60D"}
    assert spec(done(), limits={"max_run_duration": 3600}).limits.max_run_duration == 3600
    refused("max_run_duration", done(), limits={"max_run_duration": "P366D"})
    refused("max_run_duration", done(), limits={"max_run_duration": "forever"})


@pytest.mark.parametrize(("steps", "allowance"), [
    ([done()], 0),
    ([{"id": "nap", "type": "sleep", "duration": "PT1S"}], 30 * DAY),
    ([approval(timeout="P45D")], 45 * DAY),
    ([approval(timeout_hours=2)], 7200),
    ([approval(deadline="2026-12-01T00:00:00Z")], MAX_WAIT_SECONDS),
    ([form(timeout={"$ref": "input.at"})], MAX_WAIT_SECONDS),
    ([approval(timeout="P45D", next="nap"), {"id": "nap", "type": "sleep", "duration": 1}], 45 * DAY),
    ([{"id": "fan", "type": "foreach", "items": {"$ref": "input.at"}, "max_items": 2,
       "body": {"start": "nap", "steps": [{"id": "nap", "type": "sleep", "duration": 1}]}}], 30 * DAY),
])
def test_without_a_spec_limit_the_default_run_deadline_adds_the_longest_single_wait(steps, allowance):
    dumped = spec(*steps).model_dump(mode="json")
    assert default_run_allowance(dumped, hour_seconds=3600.0) == allowance


def test_the_allowance_scales_timeout_hours_with_the_recorded_hour():
    dumped = spec(approval(timeout_hours=2)).model_dump(mode="json")
    assert default_run_allowance(dumped, hour_seconds=0.5) == 1.0


# ------------------------------------------------------------------ what the Architect writes and reads


def _architect(**fields):
    from eap_schemas.architect import Allowlist, AllowlistTool, ArchitectWorkflowSpec, compile_workflow

    allow = Allowlist(tools=(AllowlistTool(id="clock.now", title="Clock", description="d", requires_approval=False),))
    written = ArchitectWorkflowSpec.model_validate(
        {"name": "W", "steps": [{"kind": "tool", "id": "now", "tool": "clock.now"}], **fields}
    )
    return compile_workflow(written, allow)


def test_the_architect_may_set_the_run_deadline():
    assert _architect(max_run_duration="P60D").limits.max_run_duration == "P60D"
    assert _architect().limits is None
    with pytest.raises(ValueError, match="at most 365 days"):
        _architect(max_run_duration="P400D")


def test_the_page_drafter_format_does_not_offer_the_run_deadline():
    from eap_schemas.architect_seed import workflow_drafter_output_schema

    assert "max_run_duration" not in workflow_drafter_output_schema()["properties"]


def test_the_capability_registry_states_the_wait_and_run_limits():
    from eap_schemas.capabilities import collect_declared

    limits = {e.id: e.limits for e in collect_declared()}
    assert limits["step.workflow"]["max_timeout_seconds"] == MAX_WAIT_SECONDS
    for kind in ("step.approval", "step.input"):
        assert limits[kind].items() >= {"max_timeout_seconds": MAX_WAIT_SECONDS, "max_timeout_hours": 168}.items()
    assert limits["feature.workflow_run_deadline"] == {"max_run_duration_seconds": MAX_RUN_DURATION_SECONDS}


def test_the_architect_gives_a_called_workflow_a_deadline():
    from eap_schemas.architect import Allowlist, AllowlistWorkflow, ArchitectWorkflowSpec, compile_workflow

    allow = Allowlist(workflows=(AllowlistWorkflow(id="child", name="Child", published_version=1, row_id=CHILD),))
    written = ArchitectWorkflowSpec.model_validate({"name": "W", "steps": [
        {"kind": "workflow", "id": "sub", "workflow": "child", "next": "end", "timeout": "P2D",
         "on_timeout": "continue", "timeout_next": "late"},
        {"kind": "workflow", "id": "late", "workflow": "child"},
    ]})
    step = compile_workflow(written, allow).steps[0]
    assert (step.timeout, step.on_timeout, step.timeout_next, step.next) == ("P2D", "continue", "late", None)
    broken = written.model_copy(
        update={"steps": (written.steps[0].model_copy(update={"timeout": "P99D"}), written.steps[1])}
    )
    with pytest.raises(ValueError, match="workflow_invalid.*at most 90 days"):
        compile_workflow(broken, allow)
