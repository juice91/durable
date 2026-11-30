"""scripts/ci/settings_registry.py: the generated configuration docs and the list of undeclared variables."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from eap_schemas import settings

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "settings_registry.py"
spec = importlib.util.spec_from_file_location("ci_settings_registry", SCRIPT)
script = importlib.util.module_from_spec(spec)
sys.modules["ci_settings_registry"] = script
spec.loader.exec_module(script)


def _tree(tmp_path: Path, source: str) -> Path:
    module = tmp_path / "apps" / "api" / "src" / "eap_api" / "thing.py"
    module.parent.mkdir(parents=True)
    module.write_text(source, encoding="utf-8")
    return tmp_path


def test_a_clean_tree_passes() -> None:
    done = subprocess.run([sys.executable, str(SCRIPT), "--check", "--base", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("source", [
    'import os\nos.environ.get("EAP_NEW_KNOB")\n',
    'import os\nos.getenv("EAP_NEW_KNOB", "1")\n',
    'import os\nos.environ["EAP_NEW_KNOB"]\n',
    'KNOB_ENV = "EAP_NEW_KNOB"\n',  # read through a constant
    'def f(env):\n    return _positive(env, "EAP_NEW_KNOB", 1)\n',  # read through a helper
])
def test_every_way_of_naming_a_variable_is_found(tmp_path, source) -> None:
    names, problems = script.scan(_tree(tmp_path, source))
    assert list(names) == ["EAP_NEW_KNOB"] and problems == []
    assert names["EAP_NEW_KNOB"].startswith("apps/api/src/eap_api/thing.py:")


def test_prose_that_mentions_a_variable_is_not_a_read(tmp_path) -> None:
    names, _ = script.scan(_tree(tmp_path, '"""Reads EAP_NEW_KNOB."""\nraise ValueError("EAP_NEW_KNOB must be set")\n'))
    assert names == {}


def test_a_composed_name_is_refused(tmp_path) -> None:
    _, problems = script.scan(_tree(tmp_path, 'import os\nkind = "x"\nos.environ.get(f"EAP_KNOB_{kind}")\n'))
    assert len(problems) == 1 and "EAP_KNOB_" in problems[0]


def test_a_new_undeclared_name_fails() -> None:
    [problem] = script.name_problems({"EAP_NEW_KNOB": "a.py:1"}, allowed=[], base=None)
    assert "EAP_NEW_KNOB" in problem and "a.py:1" in problem and "eap_schemas/settings/catalog.py" in problem


def test_declared_and_allowed_names_pass() -> None:
    read = {"EAP_WORKFLOW_MAX_DEPTH": "a.py:1", "EAP_API_DB": "b.py:2", "EAP_OLD_KNOB": "c.py:3"}
    assert script.name_problems(read, allowed=["EAP_OLD_KNOB"], base=["EAP_OLD_KNOB"]) == []


def test_a_pool_prefix_counts_only_when_its_pool_is_declared() -> None:
    assert script.name_problems({"EAP_OTHER_DB": "a.py:1"}, allowed=[], base=None)


@pytest.mark.parametrize("read,allowed", [
    ({}, ["EAP_GONE"]),  # nothing reads it
    ({"EAP_WORKFLOW_MAX_DEPTH": "a.py:1"}, ["EAP_WORKFLOW_MAX_DEPTH"]),  # declared meanwhile
])
def test_the_list_must_shrink_when_it_can(read, allowed) -> None:
    [problem] = script.name_problems(read, allowed=allowed, base=None)
    assert allowed[0] in problem and "--write" in problem


def test_the_list_may_not_grow() -> None:
    [problem] = script.name_problems({"EAP_NEW_KNOB": "a.py:1"}, allowed=["EAP_NEW_KNOB"], base=[])
    assert "EAP_NEW_KNOB" in problem and "may only shrink" in problem


def test_a_pool_prefix_counts_as_its_three_variables() -> None:
    assert script.variables({"EAP_API_DB": "a.py:1", "EAP_OLD_KNOB": "c.py:3"}) == {
        "EAP_API_DB_POOL_SIZE", "EAP_API_DB_MAX_OVERFLOW", "EAP_API_DB_POOL_TIMEOUT_SECONDS", "EAP_OLD_KNOB"}


def test_write_only_ever_removes_names() -> None:
    read = {"EAP_NEW_KNOB": "a.py:1", "EAP_OLD_KNOB": "c.py:3"}
    assert script.shrunk(read, ["EAP_OLD_KNOB", "EAP_GONE", "EAP_WORKFLOW_MAX_DEPTH"]) == ["EAP_OLD_KNOB"]


def test_the_deployment_table_lists_exactly_the_deploy_tier() -> None:
    table = script.deployment_table()
    for s in settings.SETTINGS:
        assert (f"| `{s.name}` |" in table) == (s.tier == "deploy"), s.name
    assert "| `EAP_RUN_QUEUE_WORKER_CONCURRENCY` | worker | `32` |" in table
    assert "| `EAP_WEBHOOKS_ENABLED` | API | `off` |" in table


def test_secrets_are_marked_in_the_table() -> None:
    [row] = [line for line in script.deployment_table().splitlines() if line.startswith("| `EAP_SECRETS_KEY` |")]
    assert row.endswith("**Secret.** |")


def test_the_reference_lists_tuning_and_dev_settings_with_their_rules() -> None:
    reference = script.tuning_reference()
    for s in settings.SETTINGS:
        assert (f"| `{s.name}` |" in reference) == (s.tier != "deploy"), s.name
    assert "a whole number from 1 to 10080" in reference
    assert reference.index("## Tuning") < reference.index("## Development and tests only")


def test_a_stale_generated_block_is_a_problem(tmp_path) -> None:
    config = (ROOT / script.CONFIGURATION).read_text(encoding="utf-8")
    assert script.doc_problems(config, script.tuning_reference()) == []
    stale = config.replace("| `EAP_RUN_QUEUE_WORKER_CONCURRENCY` | worker | `32` |", "| `EAP_RUN_QUEUE_WORKER_CONCURRENCY` | worker | `31` |")
    [problem] = script.doc_problems(stale, script.tuning_reference())
    assert "docs/configuration.md" in problem and "--write" in problem
    [problem] = script.doc_problems(config, "edited by hand\n")
    assert "docs/configuration-tuning.md" in problem


def test_a_document_without_the_markers_is_a_problem() -> None:
    [problem] = script.doc_problems("# Configuration\n", script.tuning_reference())
    assert "markers" in problem


# --------------------------------------------------------------------------- the deployments' own values


def _yaml_env(path: Path) -> list[dict[str, str]]:
    import yaml

    found = []
    for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        if not document:
            continue
        if document.get("kind") == "ConfigMap":
            found.append(document["data"])
        for service in (document.get("services") or {}).values():
            found.append(service.get("environment") or {})
    return [{k: str(v) for k, v in env.items() if v is not None and "${" not in str(v)} for env in found]


@pytest.mark.parametrize("path", ["deploy/k8s/configmap.yaml", "compose.yaml"])
@pytest.mark.parametrize("process", ["api", "worker"])
def test_the_shipped_settings_pass_startup_validation(path, process) -> None:
    environments = _yaml_env(ROOT / path)
    assert environments
    for env in environments:
        settings.validate(process, env)


@pytest.mark.parametrize("path", [".env.example", ".dev.env.example"])
@pytest.mark.parametrize("process", ["api", "worker"])
def test_the_documented_examples_pass_startup_validation(path, process) -> None:
    env = {}
    for line in (ROOT / path).read_text(encoding="utf-8").splitlines():
        name, found, value = line.removeprefix("# ").partition("=")
        if found and name.isidentifier() and name.isupper():
            env[name] = value.strip("'\"")
    assert len(env) > 5
    settings.validate(process, env)
