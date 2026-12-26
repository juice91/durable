"""The case loader and the pytest collection of YAML cases (no database, no platform)."""

from __future__ import annotations

from pathlib import Path

import pytest

from conformance_runner.cases import CaseError, interpolate, load_case, load_event_types

CONF = Path(__file__).resolve().parents[1]
EVENT_TYPES = load_event_types(CONF / "event-types.yaml")

pytest_plugins = ["pytester"]

VALID = """\
id: demo-valid
title: A minimal case
requirements: [NFR-3]
asserts:
  NFR-3: "The event log has no gaps."
steps:
  - request: {method: GET, path: /agents, expect_status: 200}
"""


def write(tmp_path: Path, text: str, name: str = "case.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def test_valid_case_loads(tmp_path):
    case = load_case(write(tmp_path, VALID), EVENT_TYPES)
    assert case.id == "demo-valid"
    assert case.requirements == ["NFR-3"]
    assert case.asserts == {"NFR-3": "The event log has no gaps."}
    assert [s.name for s in case.steps] == ["request"]
    assert case.crash is False
    assert case.known_failure is None


def test_unknown_step_names_file_index_and_name(tmp_path):
    text = VALID.replace("- request:", "- start_runn:")
    with pytest.raises(CaseError) as err:
        load_case(write(tmp_path, text, "bad-step.yaml"), EVENT_TYPES)
    message = str(err.value)
    assert "bad-step.yaml" in message and "steps[0]" in message and "start_runn" in message


def test_unknown_field_is_refused(tmp_path):
    text = VALID.replace("expect_status: 200", "expect_stauts: 200")
    with pytest.raises(CaseError) as err:
        load_case(write(tmp_path, text), EVENT_TYPES)
    assert "steps[0].request.expect_stauts" in str(err.value)


def test_unknown_top_level_field_is_refused(tmp_path):
    with pytest.raises(CaseError) as err:
        load_case(write(tmp_path, VALID + "invarients: [ends_once]\n"), EVENT_TYPES)
    assert "invarients" in str(err.value)


def test_requirement_without_asserts_is_refused(tmp_path):
    text = VALID.replace("requirements: [NFR-3]", "requirements: [NFR-3, FR-2.1]")
    with pytest.raises(CaseError) as err:
        load_case(write(tmp_path, text), EVENT_TYPES)
    assert "FR-2.1" in str(err.value)


def test_unlisted_event_type_is_refused(tmp_path):
    text = VALID + "expect:\n  events: {run: r, story: [run_started, 'step_begun:act']}\n"
    with pytest.raises(CaseError) as err:
        load_case(write(tmp_path, text), EVENT_TYPES)
    assert "step_begun" in str(err.value)


def test_listed_event_types_and_ellipsis_are_accepted(tmp_path):
    text = VALID + "expect:\n  events: {run: r, story: [run_started, '...', 'step_started:act', run_completed]}\n"
    load_case(write(tmp_path, text), EVENT_TYPES)


def test_invariant_must_be_known(tmp_path):
    with pytest.raises(CaseError) as err:
        load_case(write(tmp_path, VALID + "invariants: [ends_twice]\n"), EVENT_TYPES)
    assert "ends_twice" in str(err.value)


def test_interpolation_unknown_name():
    with pytest.raises(CaseError) as err:
        interpolate("{agent.id}", {})
    assert "agent" in str(err.value)


def test_interpolation_resolves_names_and_fields():
    scope = {"agent": {"id": "a-1"}, "run": "r-9"}
    assert interpolate("/agents/{agent.id}/runs/{run}", scope) == "/agents/a-1/runs/r-9"
    assert interpolate({"x": ["{run}", 3]}, scope) == {"x": ["r-9", 3]}
    # JSON text with braces is not a reference
    assert interpolate('{"tool": "lookup"}', scope) == '{"tool": "lookup"}'


def test_await_crash_alone_marks_a_case_as_crash(tmp_path):
    text = VALID.replace("steps:\n", "steps:\n  - await_crash: {}\n")
    assert load_case(write(tmp_path, text), EVENT_TYPES).crash is True


def test_crash_marker_and_strict_xfail(pytester):
    cases = pytester.mkdir("cases")
    (cases / "crashy.yaml").write_text(
        VALID.replace("demo-valid", "demo-crashy").replace(
            "steps:\n", "steps:\n  - arm_crash: {point: after_mcp_tool_call}\n"
        )
    )
    (cases / "known.yaml").write_text(
        VALID.replace("demo-valid", "demo-known") + 'known_failure: "issue 1"\n'
    )
    pytester.makeconftest(
        "from conformance_runner.plugin import *  # noqa: F403\n"
        "import pytest\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_conformance_run_case(case, config):\n"
        "    return True  # every check passes\n"
    )
    collected = pytester.runpytest("--collect-only", "-q", "-m", "crash", "-p", "no:eap_db")
    collected.stdout.fnmatch_lines(["*demo-crashy*"])
    assert "demo-known" not in collected.stdout.str()

    result = pytester.runpytest("-q", "-m", "not crash", "-p", "no:cacheprovider", "-p", "no:eap_db")
    # the known failure passed, so strict xfail turns it into a failure
    result.assert_outcomes(failed=1)
    assert "XPASS(strict)" in result.stdout.str()
