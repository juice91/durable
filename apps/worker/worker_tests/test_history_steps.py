"""Which DBOS step outputs can hold memory text (eap_worker.history_steps). A new step must be classified: forgetting a
person's memory leaves the outputs of the clean ones as they are."""

from __future__ import annotations

import json

from eap_worker import history_steps
from eap_worker.layout import RECORD_PATH


def recorded_steps() -> set[str]:
    return set(json.loads(RECORD_PATH.read_text())["steps"])


def test_every_step_of_this_build_is_classified_exactly_once():
    classified = history_steps.CARRIES_MEMORY | history_steps.CLEAN
    missing = recorded_steps() - classified
    assert not missing, f"classify these steps in eap_worker/history_steps.py: {sorted(missing)}"
    assert not classified - recorded_steps(), "these steps no longer exist"
    assert not history_steps.CARRIES_MEMORY & history_steps.CLEAN


def test_the_memory_steps_and_the_agent_operations_that_hold_text_are_scrubbed():
    for name in (
        "eap.load_memory", "eap.memory_recall", "eap.memory_index", "eap.memory_observe",
        "eap.memory_observe_write", "eap.memory_reflect", "eap-agent__model.request",
        "eap-agent__model.request_stream", "eap-observer__model.request",
        "eap-agent__dynamic_toolset__eap-spec-tools.call_tool", "DBOS.getResult", "something.nobody.classified",
    ):
        assert history_steps.carries_memory(name), name
    for name in (
        "eap.start_run", "eap.input_processors", "eap.load_history", "eap.append_event", "eap.finish_run",
        "eap-agent__dynamic_toolset__eap-spec-tools.get_tools", "eap-agent__event_stream_handler",
    ):
        assert not history_steps.carries_memory(name), name
