"""The pytest plugin: every `cases/**/*.yaml` becomes one test item.

Cases with `arm_crash` or `restart_worker` carry the marker `crash` (run them alone, in a second pass);
`known_failure` makes the item a strict xfail (a known failure that passes fails the run).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from conformance_runner.cases import Case, CaseError, EventTypes, load_case, load_event_types

EVENT_TYPES_FILE = Path(__file__).resolve().parents[2] / "event-types.yaml"
_event_types: EventTypes | None = None


def event_types() -> EventTypes:
    global _event_types
    if _event_types is None:
        _event_types = load_event_types(EVENT_TYPES_FILE)
    return _event_types


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("conformance")
    group.addoption("--target", action="store", default=None, help="target file of the build under test")
    group.addoption("--conformance-dir", action="store", default=None,
                    help="where logs and the list of suite tenants go (default: .dev/conformance)")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "crash: the case crashes or restarts the worker; run it alone, after the others")


def pytest_addhooks(pluginmanager: pytest.PytestPluginManager) -> None:
    from conformance_runner import hookspecs

    pluginmanager.add_hookspecs(hookspecs)


def pytest_collect_file(file_path: Path, parent: pytest.Collector):
    if file_path.suffix != ".yaml":
        return None
    try:
        relative = file_path.relative_to(parent.config.rootpath)
    except ValueError:
        relative = file_path
    if "cases" not in relative.parts[:-1]:
        return None
    return CaseFile.from_parent(parent, path=file_path)


class CaseFile(pytest.File):
    def collect(self):
        case = load_case(self.path, event_types())  # a CaseError is shown as a collection error
        item = CaseItem.from_parent(self, name=case.id, case=case)
        if case.crash:
            item.add_marker(pytest.mark.crash)
        if case.known_failure:
            item.add_marker(pytest.mark.xfail(strict=True, reason=case.known_failure))
        yield item


class CaseItem(pytest.Item):
    def __init__(self, *, case: Case, **kwargs) -> None:
        super().__init__(**kwargs)
        self.case = case

    def runtest(self) -> None:
        self.config.hook.pytest_conformance_run_case(case=self.case, config=self.config)

    def repr_failure(self, excinfo, style=None):
        if isinstance(excinfo.value, (AssertionError, CaseError, pytest.UsageError)):
            return f"{self.case.path.name} ({self.case.id}): {excinfo.value}"
        return super().repr_failure(excinfo, style)

    def reportinfo(self):
        return self.path, None, f"case {self.case.id}"


@pytest.hookimpl(trylast=True)
def pytest_conformance_run_case(case: Case, config: pytest.Config):
    from conformance_runner.execute import run_case_in_session

    run_case_in_session(case, config)
    return True
