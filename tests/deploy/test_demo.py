"""The demo (compose.demo.yaml, scripts/demo/, docs/demo.md): what the override enables and only there, what the outside
service counts, when the script refuses a project, and how statements become an exit status. No Docker needed; the
Compose workflow runs the demo itself."""

from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

from eap_schemas import AgentSpec
from eap_schemas.workflows import WorkflowSpec

ROOT = Path(__file__).resolve().parents[2]
ONLY_IN_THE_DEMO = ("EAP_HTTP_UNSAFE_ALLOW_HOSTS", "demo-service", "test:*")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"demo_{name}", ROOT / "scripts" / "demo" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


demo = _load("demo")
service = _load("service")


class _Loader(yaml.SafeLoader):
    pass


# Compose's merge tag: the list replaces the one of compose.yaml.
_Loader.add_constructor("!override", lambda loader, node: loader.construct_sequence(node))


@pytest.fixture(scope="module")
def base() -> dict[str, Any]:
    return yaml.safe_load((ROOT / "compose.yaml").read_text())


@pytest.fixture(scope="module")
def override() -> dict[str, Any]:
    return yaml.load((ROOT / "compose.demo.yaml").read_text(), Loader=_Loader)


# ---- the override -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["compose.yaml", ".env.example"])
def test_the_quick_start_enables_nothing_of_the_demo(name):
    text = (ROOT / name).read_text()
    assert [word for word in ONLY_IN_THE_DEMO if word in text] == []


def test_the_demo_is_a_stack_of_its_own(base, override):
    assert override["name"] == demo.PROJECT != base["name"]
    # Every volume, so that the script can tell its own from another installation's.
    assert set(override["volumes"]) == set(base["volumes"])
    for volume in override["volumes"].values():
        assert volume["labels"] == {demo.LABEL: "1"}
    # Its own image tag: building the demo never retags the images an installation runs.
    for name, service_ in override["services"].items():
        assert service_["image"].endswith(":${EAP_IMAGE_TAG:-demo}"), name
    assert override["services"]["studio"]["ports"] == ["127.0.0.1:${EAP_DEMO_PORT:-3100}:3000"]


def test_the_demo_allows_scripted_models_and_one_private_host(override):
    for name in ("api", "worker"):
        env = override["services"][name]["environment"]
        assert env["EAP_ALLOWED_MODELS"] == "test:*", name
        assert env["EAP_HTTP_UNSAFE_ALLOW_HOSTS"] == "demo-service:8080", name
        assert env["EAP_ALLOWED_TOOLS"] == "http.request_unsafe,workflow.return", name
    outside = override["services"]["demo-service"]
    assert "ports" not in outside
    assert demo.SERVICE == "http://demo-service:8080"


# ---- the definitions ----------------------------------------------------------------------------------------------

AGENT = "11111111-1111-1111-1111-111111111111"


@pytest.mark.parametrize(
    "spec",
    [demo.order_workflow("a", AGENT, 3), demo.review_workflow("b", AGENT, 3), demo.lost_answer_workflow("c")],
    ids=["order", "review", "lost-answer"],
)
def test_the_workflows_are_valid(spec):
    WorkflowSpec.model_validate(spec)


def test_both_workflows_pin_the_same_version():
    steps = [
        next(s for s in spec["steps"] if s["type"] == "agent")
        for spec in (demo.order_workflow("a", AGENT, 3), demo.review_workflow("b", AGENT, 3))
    ]
    assert {(s["agent_id"], s["version"]) for s in steps} == {(AGENT, 3)}


def test_the_reviewer_is_a_scripted_model():
    spec = AgentSpec.model_validate(demo.agent_spec("Reviewer", demo.FIRST_RULES))
    assert (spec.model.provider, spec.model.name) == ("test", "context")


# ---- the outside service ------------------------------------------------------------------------------------------


@pytest.fixture
def outside():
    server = service.Service(("127.0.0.1", 0), hold_seconds=30)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()


def _call(server, path: str, body: dict | None = None):
    data = None if body is None else json.dumps(body).encode()
    url = f"http://127.0.0.1:{server.server_address[1]}{path}"
    with urllib.request.urlopen(url, data=data, timeout=10) as response:
        return response.status, json.loads(response.read())


def test_the_service_counts_every_request_and_keeps_what_was_posted(outside):
    assert _call(outside, "/orders/b1")[1] == service.ORDERS
    assert _call(outside, "/results/b1", {"review": "ok"})[0] == 201
    assert _call(outside, "/results/b1", {"review": "again"})[0] == 201
    assert _call(outside, "/_demo/counts")[1] == {"GET /orders/b1": 1, "POST /results/b1": 2}
    assert _call(outside, "/_demo/received/results/b1")[1] == [{"review": "ok"}, {"review": "again"}]


def test_a_lost_answer_is_counted_and_never_answered(outside):
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
        _call(outside, "/lossy/b1", {"note": "x"})
    assert _call(outside, "/_demo/counts")[1] == {"POST /lossy/b1": 1}


def test_a_held_request_waits_once(outside):
    assert _call(outside, "/_demo/hold", {"path": "/budget/b1"})[0] == 200
    held = threading.Thread(target=_call, args=(outside, "/budget/b1"), daemon=True)
    held.start()
    held.join(0.5)
    assert held.is_alive()
    # The next request of the same path is answered at once: that is the one the restarted worker makes.
    assert _call(outside, "/budget/b1")[1] == service.BUDGET
    assert _call(outside, "/_demo/counts")[1] == {"GET /budget/b1": 2}
    outside.release.set()
    held.join(10)
    assert not held.is_alive()


# ---- the script ---------------------------------------------------------------------------------------------------


def _demo_with(docker: dict[str, str], monkeypatch) -> Any:
    """A Demo whose `docker` calls are answered from `docker` (first key contained in the call)."""
    stack = demo.Demo("durable-demo", 3100)
    calls: list[str] = []

    def run(args, *, quiet=False):
        call = " ".join(args)
        calls.append(call)
        return next((out for key, out in docker.items() if key in call), "")

    monkeypatch.setattr(stack, "run", run)
    stack.calls = calls
    return stack


OF_PROJECT = "label=com.docker.compose.project=durable-demo"


@pytest.mark.parametrize(
    "docker",
    [
        {},  # nothing there yet
        {  # the demo's own
            f"volume ls -q --filter {OF_PROJECT}": "durable-demo_secrets\n",
            "volume ls -q --filter label=io.durable.demo": "durable-demo_secrets\n",
            "volume ls -q": "durable-demo_secrets\neap-quickstart_secrets\n",
            "ps -aq": "abc\n",
        },
    ],
    ids=["new", "its own"],
)
def test_the_demo_uses_a_new_project_or_its_own(docker, monkeypatch):
    _demo_with(docker, monkeypatch).refuse_foreign_project()


@pytest.mark.parametrize(
    "docker",
    [
        {f"volume ls -q --filter {OF_PROJECT}": "durable-demo_secrets\n"},
        # A volume made by hand under a name `down -v` would remove.
        {"volume ls -q --filter label=": "", "volume ls -q": "durable-demo_postgres_data\n"},
        {"ps -aq": "abc\n"},
    ],
    ids=["unlabelled volume", "unlabelled volume by name", "containers without a demo volume"],
)
def test_removal_refuses_another_installation(docker, monkeypatch):
    stack = _demo_with(docker, monkeypatch)
    with pytest.raises(SystemExit, match="is not a demo"):
        stack.remove()
    assert not any(" down " in call for call in stack.calls)


def test_every_compose_call_names_the_project_and_both_files():
    assert demo.Demo("p", 1).compose_command == [
        "docker", "compose", "-p", "p", "-f", "compose.yaml", "-f", "compose.demo.yaml",
    ]


def test_one_false_observation_makes_the_statement_and_the_run_false(capsys):
    reports = [demo.Report(n) for n in (1, 2, 3, 4)]
    for report in reports:
        report.saw(True, "fine")
    assert demo.verdicts(reports) == 0
    reports[1].saw(False, "requests that sent the result: 2")
    reports[1].saw(True, "a later observation does not undo it")
    assert demo.verdicts(reports) == 1
    out = capsys.readouterr().out
    assert f"2. FALSE  {demo.STATEMENTS[1]}" in out


def test_a_statement_nothing_was_observed_for_is_not_true(capsys):
    reports = [demo.Report(n) for n in (1, 2, 3, 4)]
    for report in reports[:3]:
        report.saw(True, "fine")
    assert demo.verdicts(reports) == 1
    assert "4. NOT CHECKED" in capsys.readouterr().out


# ---- the guide and the workflow -----------------------------------------------------------------------------------


def test_the_guide_names_the_commands_and_is_linked():
    guide = (ROOT / "docs" / "demo.md").read_text()
    for command in (
        "python3 scripts/demo/demo.py", "--manual-approval", "--set-password", "--remove", "scripted",
        "http.request_unsafe",
    ):
        assert command in guide, command
    assert "(demo.md)" in (ROOT / "docs" / "quickstart-compose.md").read_text()
    assert "(demo.md)" in (ROOT / "docs" / "overview.md").read_text()


def test_the_compose_workflow_runs_the_demo_on_the_images_it_built():
    workflow = (ROOT / ".github" / "workflows" / "compose.yml").read_text()
    smoke = workflow.index("compose_smoke.py --project")
    run = workflow.index('python3 scripts/demo/demo.py --project "$PROJECT-demo"')
    assert smoke < run and "--no-build" in workflow[run:run + 200]
    assert '"${PROJECT}-demo"' in (ROOT / "scripts" / "ci" / "compose_runner.sh").read_text()
