"""up.sh with an incompatible release: a new application version on its own StatefulSet, beside the one that runs.

Stubbed docker and kubectl (fake_bin.sh); deploy/README.md, "Zero-downtime deploys".
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from kustomize_util import kustomize_docs
from test_scripts import REPO_ROOT, _at, _env, _install_stubs, _log, _run, _secrets_env

SHA = subprocess.check_output(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"], text=True).strip()[:12]
NEW_VERSION, NEW_SET = f"v-{SHA}", f"worker-{SHA}"
OLDER_VERSION, OLDER_SET = "v-0123456789ab", "worker-0123456789ab"


def layout(compat: str = "aaaaaaaaaaaa", contracts: str = "", patches: str = "") -> str:
    return f"compat={compat} fingerprint={compat} patches={patches} contracts={contracts} overlap=1"


INCOMPATIBLE = {"STUB_LAYOUT_RUNNING": layout(), "STUB_LAYOUT_NEW": layout("bbbbbbbbbbbb")}
BUSY = {**INCOMPATIBLE, "STUB_VERSION_COUNTS": "m1=3"}
API_DOWN = "scale deployment/api --replicas=0"
PREVIOUS_API = "set image deployment/api api=pydanticos-python:previous000"


def _up(tmp: Path, extra: dict[str, str]):
    defaults = {"PYDANTICOS_MIGRATE_LOCK_DELAY": "0", "STUB_KEEP_APPLIED": "1", "PYDANTICOS_DEPLOY_MODE": "auto"}
    env = _env(tmp, _install_stubs(tmp), {**defaults, **extra})
    proc = _run("up.sh", env, ["--secrets-env", str(_secrets_env(tmp))], timeout=90)
    return proc, _log(env)


def _applied(tmp: Path, name: str) -> dict[tuple[str, str], dict]:
    paths = sorted(tmp.glob(f"applied_*_{name}.yaml"), key=lambda p: int(p.name.split("_")[1]))
    docs = [d for d in yaml.safe_load_all(paths[-1].read_text()) if d]
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}


def _env_of(doc: dict) -> dict[str, str]:
    return {e["name"]: e.get("value") for e in doc["spec"]["template"]["spec"]["containers"][0]["env"]}


def _lines(log: str, *words: str) -> list[str]:
    return [line for line in log.splitlines() if line.startswith("kubectl ") and all(w in line for w in words)]


def _changed(log: str, set_name: str) -> list[str]:
    """The commands that scaled, re-imaged, patched or deleted a StatefulSet."""
    found = []
    for line in _lines(log, f" {set_name}") + _lines(log, f"statefulset/{set_name} "):
        words = line.split()
        if {"scale", "set", "patch", "delete", "restart"} & set(words) and (
            set_name in words or f"statefulset/{set_name}" in words
        ):
            found.append(line)
    return found


# ---- the path ----------------------------------------------------------------------------------------------------------


def test_an_incompatible_release_starts_a_new_version_beside_the_old_one(tmp_path: Path):
    proc, log = _up(tmp_path, BUSY)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Deploy mode: versioned, because the release is incompatible" in proc.stdout
    assert f"New runs go to application version {NEW_VERSION} (statefulset/{NEW_SET})" in proc.stdout
    assert "version m1 (statefulset/worker) keeps running beside it" in proc.stdout
    assert "Version m1 has 3 unfinished workflows now." in proc.stdout
    # Nothing waits, the API never stops, and the old workers are neither stopped nor re-imaged.
    assert API_DOWN not in log and "FROM public.runs" not in log
    assert "statefulset/worker --replicas=0" not in log and "set image" not in log
    migrated = _at(log, "patch job migrate")
    released = _at(log, f"EAP_CURRENT_APP_VERSION={NEW_VERSION}", migrated)
    ready = _at(log, f"rollout status statefulset/{NEW_SET}", _at(log, f"scale statefulset/{NEW_SET} --replicas=1", released))
    api = _at(log, "pydanticos-rendered-apps.", ready)  # workers before the API
    rolled = _at(log, "rollout status deployment/api", api)
    # What is left of the old version is counted after the new API serves, and stays.
    _at(log, "application_version = 'm1'", rolled)
    assert (
        "Version m1: 3 unfinished workflows remain on statefulset/worker (1 replica)." in proc.stdout
    ), proc.stdout
    assert "delete statefulset" not in log
    assert _lines(log, "patch statefulset worker ", "pydanticos.dev/secrets-checksum")
    assert f"Application version {NEW_VERSION} (statefulset/{NEW_SET}) takes new runs." in proc.stdout


def test_the_new_version_has_its_own_set_and_the_api_enqueues_for_it(tmp_path: Path):
    proc, _ = _up(tmp_path, BUSY)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    core, apps = _applied(tmp_path, "rendered-core"), _applied(tmp_path, "rendered-apps")
    worker = core[("StatefulSet", NEW_SET)]
    assert ("StatefulSet", "worker") not in core  # the old set's template is left alone
    assert worker["spec"]["selector"]["matchLabels"] == {
        "app.kubernetes.io/name": "worker", "pydanticos.dev/worker-set": NEW_SET,
    }
    assert worker["spec"]["template"]["metadata"]["labels"] == worker["spec"]["selector"]["matchLabels"]
    assert worker["spec"]["serviceName"] == "worker" and ("Service", "worker") in core
    assert _env_of(worker)["EAP_APP_VERSION"] == NEW_VERSION
    assert _env_of(worker)["EAP_WORKER_NEWER_SCHEMA"] == "allow"
    assert _env_of(apps[("Deployment", "api")])["EAP_APP_VERSION"] == NEW_VERSION
    # Only the worker StatefulSet is renamed.
    assert ("StatefulSet", "postgres") in core


def test_a_drained_old_version_is_removed(tmp_path: Path):
    proc, log = _up(tmp_path, INCOMPATIBLE)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    removed = _at(log, "delete statefulset worker --ignore-not-found")
    assert removed > _at(log, "rollout status deployment/api")
    assert "Version m1 has no unfinished workflows: removed statefulset/worker." in proc.stdout


def test_the_deploy_waits_a_while_for_short_runs_of_the_old_version(tmp_path: Path):
    # Counted once before anything is touched (3), then finished.
    proc, log = _up(tmp_path, {**BUSY, "STUB_COUNTS_AFTER": "", "PYDANTICOS_RETIRE_WAIT": "30"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "delete statefulset worker --ignore-not-found" in log


def test_a_count_that_fails_after_the_rollout_keeps_the_old_version(tmp_path: Path):
    bindir = _install_stubs(tmp_path)
    stub = bindir / "stub"
    # The query breaks once the new API serves.
    stub.write_text(
        stub.read_text().replace(
            'case "$tool" in\n  docker)',
            'if [[ " $* " == *"workflow_status"* && -e "$STUB_STATE/api_rolled" ]]; then exit 2; fi\n'
            '[[ " $* " != *" rollout status deployment/api "* ]] || : >"$STUB_STATE/api_rolled"\n'
            'case "$tool" in\n  docker)',
        )
    )
    env = _env(tmp_path, bindir, {**INCOMPATIBLE, "PYDANTICOS_DEPLOY_MODE": "auto"})
    proc = _run("up.sh", env, ["--secrets-env", str(_secrets_env(tmp_path))], timeout=90)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "version m1 stays (statefulset/worker): its runs could not be counted" in proc.stderr
    assert "delete statefulset" not in _log(env)


def test_a_compatible_release_after_a_versioned_one_updates_that_version(tmp_path: Path):
    proc, log = _up(tmp_path, {
        "STUB_LAYOUT_RUNNING": layout(), "STUB_LAYOUT_NEW": layout(), "STUB_CURRENT_VERSION": OLDER_VERSION,
        "STUB_WORKER_SETS": f"worker {OLDER_SET}", "STUB_VERSION_COUNTS": "m1=2",
    })
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "pause-and-resume" in proc.stdout and f"version {OLDER_VERSION}" in proc.stdout
    _at(log, f"scale statefulset/{OLDER_SET} --replicas=0")
    _at(log, f"rollout status statefulset/{OLDER_SET}")
    core = _applied(tmp_path, "rendered-core")
    assert _env_of(core[("StatefulSet", OLDER_SET)])["EAP_APP_VERSION"] == OLDER_VERSION
    assert f"EAP_CURRENT_APP_VERSION={OLDER_VERSION}" in log
    # The version before it still holds runs: untouched but for its checksum.
    assert "statefulset/worker --replicas=0" not in log
    assert "Version m1: 2 unfinished workflows remain on statefulset/worker" in proc.stdout


def test_going_back_to_a_version_that_is_still_there_takes_its_set_up_again(tmp_path: Path):
    proc, log = _up(tmp_path, {
        **INCOMPATIBLE, "STUB_WORKER_SETS": f"worker {NEW_SET}",
        "STUB_LAYOUT_OLDER": layout("bbbbbbbbbbbb"), "STUB_VERSION_COUNTS": f"m1=1 {NEW_VERSION}=4",
    })
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"Version {NEW_VERSION}:" not in proc.stdout  # it is the current one now, not an older one
    assert f"delete statefulset {NEW_SET}" not in log


@pytest.mark.parametrize(
    "failure", [{"STUB_MIGRATE_STATUS": "failed"}, {"STUB_FAIL_ONCE": "rollout status deployment/api"}],
    ids=["before-the-switch", "after-the-switch"],
)
def test_a_failed_return_to_an_existing_version_never_removes_it(tmp_path: Path, failure: dict[str, str]):
    proc, log = _up(tmp_path, {
        **INCOMPATIBLE, **failure, "STUB_WORKER_SETS": f"worker {NEW_SET}",
        "STUB_LAYOUT_OLDER": layout("bbbbbbbbbbbb"),
    })
    assert proc.returncode != 0
    assert f"delete statefulset {NEW_SET}" not in log
    assert _changed(log, NEW_SET)[-1].endswith("--replicas=1")


def test_a_set_of_that_name_that_cannot_be_resumed_refuses_the_deploy(tmp_path: Path):
    proc, log = _up(tmp_path, {
        **INCOMPATIBLE, "STUB_WORKER_SETS": f"worker {NEW_SET}", "STUB_LAYOUT_OLDER": layout("cccccccccccc"),
    })
    assert proc.returncode == 1
    assert f"statefulset/{NEW_SET} exists and this build cannot resume its runs" in proc.stderr
    assert " scale " not in log


def test_a_forced_drain_keeps_the_version_and_leaves_older_ones_running(tmp_path: Path):
    proc, log = _up(tmp_path, {
        **BUSY, "PYDANTICOS_DEPLOY_MODE": "drain", "STUB_WORKER_SETS": f"worker {OLDER_SET}",
        "STUB_VERSION_COUNTS": f"{OLDER_VERSION}=1",
    })
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "(application version m1)" in proc.stdout
    assert API_DOWN in log
    assert not [line for line in _changed(log, OLDER_SET) if "patch" not in line]
    assert f"Version {OLDER_VERSION}: 1 unfinished workflows remain" in proc.stdout


def test_a_forced_drain_across_an_incompatible_change_says_what_is_carried_over(tmp_path: Path):
    proc, _ = _up(tmp_path, {**BUSY, "PYDANTICOS_DEPLOY_MODE": "drain"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Warning: 3 unfinished workflows of version m1 are carried over to the new build" in proc.stderr


# ---- what is refused ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (
            {"STUB_LAYOUT_RUNNING": "compat=aaaaaaaaaaaa fingerprint=111111111111 patches="},
            "the running workers cannot run beside another version",
        ),
        (
            {"STUB_LAYOUT_NEW": layout("bbbbbbbbbbbb", "0051_drop")},
            "cannot run on its schema (contract migrations: 0051_drop)",
        ),
        (
            {"STUB_WORKER_SETS": f"worker {OLDER_SET} worker-ba9876543210",
             "STUB_VERSION_COUNTS": f"m1=1 {OLDER_VERSION}=1 v-ba9876543210=1"},
            "3 older worker versions would hold runs, and at most 2 may",
        ),
        (
            {"STUB_WORKER_SETS": f"worker {OLDER_SET}", "STUB_VERSION_COUNTS": "m1=1",
             "PYDANTICOS_MAX_OLD_VERSIONS": "0"},
            "at most 0 may",
        ),
    ],
    ids=["no-overlap", "contract", "too-many", "limit-zero"],
)
def test_a_versioned_deploy_that_cannot_overlap_is_refused(tmp_path: Path, extra: dict[str, str], reason: str):
    proc, log = _up(tmp_path, {**INCOMPATIBLE, **extra})
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "Deploy refused, nothing was changed: " in proc.stderr and reason in proc.stderr
    assert " scale " not in log and "patch job migrate" not in log and "delete statefulset" not in log
    # The marker that holds back backups is gone again.
    if "delete configmap deploy-in-progress" in log:
        assert log.rindex("delete configmap deploy-in-progress") > log.rindex("create configmap deploy-in-progress")


@pytest.mark.parametrize("mode", ["auto", "drain"])
def test_a_contract_migration_never_strands_an_older_version(tmp_path: Path, mode: str):
    contract = layout("bbbbbbbbbbbb", "0051_drop")
    extra = {
        "STUB_LAYOUT_RUNNING": contract, "STUB_LAYOUT_NEW": contract, "STUB_LAYOUT_OLDER": layout(),
        "STUB_WORKER_SETS": f"worker {OLDER_SET}", "STUB_VERSION_COUNTS": f"{OLDER_VERSION}=2",
        "PYDANTICOS_DEPLOY_MODE": mode,
    }
    proc, log = _up(tmp_path, extra)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"version {OLDER_VERSION} (statefulset/{OLDER_SET}): 2 unfinished workflows" in proc.stderr
    assert "cancel those runs" in proc.stderr
    assert " scale " not in log and "patch job migrate" not in log


def test_a_drained_version_that_cannot_run_on_the_new_schema_goes_before_the_migration(tmp_path: Path):
    contract = layout("bbbbbbbbbbbb", "0051_drop")
    proc, log = _up(tmp_path, {
        "STUB_LAYOUT_RUNNING": contract, "STUB_LAYOUT_NEW": contract, "STUB_LAYOUT_OLDER": layout(),
        "STUB_WORKER_SETS": f"worker {OLDER_SET}",
    })
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _at(log, f"delete statefulset {OLDER_SET}") < _at(log, "patch job migrate")
    assert log.count(f"delete statefulset {OLDER_SET}") == 1


def test_runs_that_cannot_be_counted_stop_the_deploy(tmp_path: Path):
    proc, log = _up(tmp_path, {**INCOMPATIBLE, "STUB_COUNTS_FAIL": "1"})
    assert proc.returncode == 1
    assert "The deploy stops before touching anything." in proc.stderr
    assert " scale " not in log and "delete statefulset" not in log


# ---- failures ----------------------------------------------------------------------------------------------------------


def test_a_failed_migration_removes_the_new_version_and_leaves_the_old_alone(tmp_path: Path):
    proc, log = _up(tmp_path, {**BUSY, "STUB_MIGRATE_STATUS": "failed"})
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert not _changed(log, "worker") and API_DOWN not in log and PREVIOUS_API not in log
    # The new set was applied (with no pods) and goes again; the release was never switched.
    assert f"delete statefulset {NEW_SET} --ignore-not-found" in log
    assert "from-literal=EAP_CURRENT_APP_VERSION" not in log
    assert "Service was restored" in proc.stderr


@pytest.mark.parametrize("failing", [f"rollout status statefulset/{NEW_SET}", "rollout status deployment/api"])
def test_a_failed_rollout_goes_back_to_the_previous_version(tmp_path: Path, failing: str):
    proc, log = _up(tmp_path, {**BUSY, "STUB_FAIL_ONCE": failing})
    assert proc.returncode != 0
    back = _at(log, "EAP_CURRENT_APP_VERSION=m1", _at(log, failing))
    promoted = _at(log, "exec statefulset/worker -- python -m eap_worker.versions promote m1", back)
    stopped = _at(log, f"scale statefulset/{NEW_SET} --replicas=0", promoted)
    _at(log, f"delete statefulset {NEW_SET} --ignore-not-found", stopped)
    assert not _changed(log, "worker")
    if failing.endswith("api"):
        assert _at(log, PREVIOUS_API) < back  # the API stops enqueuing for the new version first
    assert "had nothing to run. New runs go to version m1." in proc.stderr
    assert "Service was restored" in proc.stderr


def test_a_new_version_that_already_holds_runs_is_not_removed(tmp_path: Path):
    proc, log = _up(tmp_path, {
        **BUSY, "STUB_VERSION_COUNTS": f"m1=3 {NEW_VERSION}=2", "STUB_FAIL_ONCE": "rollout status deployment/api",
    })
    assert proc.returncode != 0
    assert f"delete statefulset {NEW_SET}" not in log
    _at(log, f"scale statefulset/{NEW_SET} --replicas=1", _at(log, f"scale statefulset/{NEW_SET} --replicas=0"))
    assert f"version {NEW_VERSION} has 2 unfinished workflows that only it can run" in proc.stderr


def test_a_migrated_database_keeps_the_new_release_and_the_old_workers(tmp_path: Path):
    proc, log = _up(tmp_path, {
        **BUSY, "STUB_SCHEMA_ADVANCES": "1", "STUB_FAIL_ONCE": f"rollout status statefulset/{NEW_SET}",
    })
    assert proc.returncode != 0
    assert "set image" not in log and "delete statefulset" not in log
    assert not _changed(log, "worker")
    after = _at(log, "delete job migrate --ignore-not-found --cascade=foreground")
    _at(log, "pydanticos-rendered-apps.", after)
    _at(log, f"scale statefulset/{NEW_SET} --replicas=1", after)
    assert f"statefulset/{NEW_SET} (version {NEW_VERSION}) stays with the NEW image." in proc.stderr


def test_a_broken_pooler_restarts_the_old_workers_too(tmp_path: Path):
    proc, log = _up(tmp_path, {**BUSY, "STUB_FAIL_ONCE": "rollout status deployment/pgbouncer"})
    assert proc.returncode != 0
    patched = _at(log, "patch configmap pydanticos-config")
    _at(log, "rollout restart statefulset/worker", patched)
    _at(log, "rollout restart deployment/api", patched)


# ---- the operator's commands and the manifests -------------------------------------------------------------------------


def _tool(tmp: Path, script: str, extra: dict[str, str], *args: str):
    env = _env(tmp, _install_stubs(tmp), extra)
    proc = _run(script, env, list(args), timeout=30)
    return proc, _log(env)


VERSIONS = {"STUB_WORKER_SETS": f"worker {OLDER_SET}", "STUB_CURRENT_VERSION": OLDER_VERSION}


def test_workers_status_lists_the_versions_and_the_older_ones_runs(tmp_path: Path):
    proc, log = _tool(tmp_path, "workers.sh", {**VERSIONS, "STUB_VERSION_COUNTS": f"m1=1 {OLDER_VERSION}=7"}, "status")
    assert proc.returncode == 0, proc.stderr
    assert "statefulset/worker: application version m1 (older), 1 unfinished workflows" in proc.stdout
    assert f"statefulset/{OLDER_SET}: application version {OLDER_VERSION} (current), 7" in proc.stdout
    assert "run-1  PENDING  eap.workflow_run" in proc.stdout
    assert "delete statefulset" not in log and "postgres" not in proc.stdout


@pytest.mark.parametrize(("count", "removed"), [("0", True), ("1", False)])
def test_workers_retire_removes_only_drained_older_versions(tmp_path: Path, count: str, removed: bool):
    proc, log = _tool(tmp_path, "workers.sh", {**VERSIONS, "STUB_VERSION_COUNTS": f"m1={count}"}, "retire")
    assert proc.returncode == 0, proc.stderr
    assert ("delete statefulset worker " in log) == removed
    assert f"delete statefulset {OLDER_SET}" not in log  # the current version stays, drained or not


def test_down_stops_every_versions_workers(tmp_path: Path):
    proc, log = _tool(tmp_path, "down.sh", VERSIONS)
    assert proc.returncode == 0, proc.stderr
    assert f"scale statefulset/worker statefulset/{OLDER_SET} deployment/api" in log


def test_the_manifests_give_each_pod_its_version() -> None:
    docs = {(d["kind"], d["metadata"]["name"]): d for d in kustomize_docs()}
    worker, api = docs[("StatefulSet", "worker")], docs[("Deployment", "api")]
    assert _env_of(worker)["EAP_APP_VERSION"] == _env_of(api)["EAP_APP_VERSION"] == "@@APP_VERSION@@"
    assert docs[("ConfigMap", "pydanticos-config")]["data"]["EAP_APP_VERSION"] == "m1"
    sources = worker["spec"]["template"]["spec"]["containers"][0]["envFrom"]
    assert {"configMapRef": {"name": "pydanticos-release", "optional": True}} in sources
    # The first set keeps its selector, which Kubernetes does not let a deploy change.
    assert worker["spec"]["selector"]["matchLabels"] == {"app.kubernetes.io/name": "worker"}
