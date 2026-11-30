"""up.sh chooses how to deploy from the workflow layouts: pause the runs and keep the API up, or drain on request.
Incompatible releases: test_versioned_deploy.py.

Stubbed docker and kubectl (fake_bin.sh); deploy/README.md, "Zero-downtime deploys".
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kustomize_util import kustomize_docs
from test_scripts import _at, _env, _install_stubs, _log, _run, _secrets_env

OLD = "compat=aaaaaaaaaaaa fingerprint=111111111111 patches="
SAME = {"STUB_LAYOUT_RUNNING": OLD, "STUB_LAYOUT_NEW": OLD}
PATCHED = {"STUB_LAYOUT_RUNNING": OLD, "STUB_LAYOUT_NEW": "compat=aaaaaaaaaaaa fingerprint=222222222222 patches=v2"}
TUNNEL = ""  # no extra secret fields
OPENFGA = "OPENFGA_DB_PASSWORD=openfgadbpass0123456\nOPENFGA_PRESHARED_KEY=presharedkey0123456789\n"
PREVIOUS_WORKER = "set image statefulset/worker worker=pydanticos-python:previous000"
PREVIOUS_API = "set image deployment/api api=pydanticos-python:previous000"
PREVIOUS_STUDIO = "set image deployment/studio studio=pydanticos-studio:previous000"
API_DOWN = "scale deployment/api --replicas=0"


def _up(tmp: Path, extra: dict[str, str], secrets_extra: str = ""):
    defaults = {"PYDANTICOS_MIGRATE_LOCK_DELAY": "0", "STUB_KEEP_APPLIED": "1", "PYDANTICOS_DEPLOY_MODE": "auto"}
    env = _env(tmp, _install_stubs(tmp), {**defaults, **extra})
    secrets = _secrets_env(tmp)
    secrets.write_text(secrets.read_text() + secrets_extra)
    proc = _run("up.sh", env, ["--secrets-env", str(secrets)], timeout=60)
    return proc, _log(env)


def _applied(tmp: Path, name: str) -> list[dict]:
    """The documents of the applied manifest files called `name` (rendered, rendered-core, ...)."""
    paths = sorted(tmp.glob(f"applied_*_{name}.yaml"), key=lambda p: int(p.name.split("_")[1]))
    return [d for path in paths[-1:] for d in yaml.safe_load_all(path.read_text()) if d]


def _deployments(docs: list[dict]) -> dict[str, int]:
    return {d["metadata"]["name"]: d["spec"]["replicas"] for d in docs if d["kind"] == "Deployment"}


def test_an_unchanged_layout_pauses_the_runs_and_never_stops_the_api(tmp_path: Path):
    proc, log = _up(tmp_path, SAME, TUNNEL)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Deploy mode: pause-and-resume, because the workflow layout is unchanged" in proc.stdout
    assert API_DOWN not in log
    assert "scale deployment/studio --replicas=0" not in log
    assert "FROM public.runs" not in log  # no drain
    # The running image is read before the build, which may reuse its tag, and no image is ever pulled for it.
    assert _at(log, "-m eap_worker.layout") < _at(log, " build ")
    assert all("--pull never --network none" in line for line in log.splitlines() if "eap_worker.layout" in line)
    stopped = _at(log, "scale statefulset/worker --replicas=0")
    core = _at(log, "pydanticos-rendered-core.", stopped)
    migrated = _at(log, "patch job migrate", core)
    workers = _at(log, "rollout status statefulset/worker", _at(log, "scale statefulset/worker --replicas=1", migrated))
    apps = _at(log, "pydanticos-rendered-apps.", workers)  # workers before the API
    _at(log, "rollout status deployment/api", apps)
    assert log.count("pydanticos-rendered-apps.") == 1


def test_the_api_and_studio_are_applied_apart_at_their_running_replica_counts(tmp_path: Path):
    proc, log = _up(tmp_path, {**SAME, "STUB_API_REPLICAS": "2", "STUB_WORKER_REPLICAS": "3"}, TUNNEL)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    core, apps = _applied(tmp_path, "rendered-core"), _applied(tmp_path, "rendered-apps")
    expected = {"api": 2, "studio": 1}
    assert _deployments(apps) == expected
    assert [d["kind"] for d in apps] == ["Deployment"] * len(expected)
    assert not set(_deployments(core)) & set(expected)
    # Nothing is lost or duplicated by the split: the Services, the worker and the Job are in the first part.
    assert {("Service", "api"), ("StatefulSet", "worker"), ("Job", "migrate"), ("Deployment", "pgbouncer")} <= {
        (d["kind"], d["metadata"]["name"]) for d in core
    }
    assert len(core) + len(apps) == len(kustomize_docs())
    assert "scale deployment/api --replicas=2" in log
    assert "scale statefulset/worker --replicas=3" in log


def test_a_pause_keeps_the_identity_services_running_while_their_manifests_apply(tmp_path: Path):
    proc, _ = _up(tmp_path, SAME, OPENFGA)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _deployments(_applied(tmp_path, "iam-rendered-running")) == {"openfga": 1, "zitadel": 0}


def test_a_compatibly_changed_layout_still_pauses(tmp_path: Path):
    proc, log = _up(tmp_path, PATCHED)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "pause-and-resume, because the workflow layout changed compatibly (fingerprint 111111111111 -> 222222222222" in proc.stdout
    assert API_DOWN not in log


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({**SAME, "STUB_ABSENT": "worker"}, "no release is running"),
        ({**SAME, "PYDANTICOS_DEPLOY_MODE": "drain"}, "PYDANTICOS_DEPLOY_MODE=drain"),
        ({"PYDANTICOS_DEPLOY_MODE": "drain"}, "PYDANTICOS_DEPLOY_MODE=drain"),
    ],
    ids=["first-install", "forced", "forced-without-layouts"],
)
def test_a_first_install_or_a_forced_drain_says_why(tmp_path: Path, extra: dict[str, str], reason: str):
    proc, log = _up(tmp_path, extra)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Deploy mode: drain, because " in proc.stdout
    assert reason in proc.stdout
    drained = _at(log, "FROM public.runs", _at(log, API_DOWN))
    assert drained < _at(log, "patch job migrate")
    assert "rendered-core" not in log


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (
            {"STUB_LAYOUT_RUNNING": "compat=aaaaaaaaaaaa fingerprint=333333333333 patches=v1,v2",
             "STUB_LAYOUT_NEW": "compat=aaaaaaaaaaaa fingerprint=222222222222 patches=v2"},
            "the new build lacks patch markers the running one records (v1)",
        ),
        ({"STUB_LAYOUT_RUNNING": OLD}, "the workflow layout of the new image could not be verified"),
        ({"STUB_LAYOUT_NEW": OLD}, "reports no workflow layout"),
        ({"STUB_LAYOUT_RUNNING": "warning: something else", "STUB_LAYOUT_NEW": OLD}, "reports no workflow layout"),
    ],
    ids=["older-build", "new-unverified", "running-unknown", "garbled"],
)
def test_what_cannot_resume_or_be_told_is_refused_before_anything_changes(
    tmp_path: Path, extra: dict[str, str], reason: str
):
    proc, log = _up(tmp_path, extra)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "Deploy refused, nothing was changed: " in proc.stderr and reason in proc.stderr
    assert "PYDANTICOS_DEPLOY_MODE=drain" in proc.stderr
    assert " scale " not in log and " apply " not in log


def test_an_unknown_deploy_mode_stops_before_anything_happens(tmp_path: Path):
    proc, log = _up(tmp_path, {**SAME, "PYDANTICOS_DEPLOY_MODE": "pause"})
    assert proc.returncode == 1
    assert "PYDANTICOS_DEPLOY_MODE must be auto or drain." in proc.stderr
    assert " build " not in log and " scale " not in log


def test_a_failed_migration_in_a_pause_resumes_the_previous_workers(tmp_path: Path):
    proc, log = _up(tmp_path, {**SAME, "STUB_MIGRATE_STATUS": "failed"})
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert PREVIOUS_WORKER in log
    # The API and Studio were never touched.
    assert API_DOWN not in log
    assert PREVIOUS_API not in log and PREVIOUS_STUDIO not in log
    assert "rendered-apps" not in log
    assert "Service was restored" in proc.stderr


def test_a_worker_that_will_not_stop_in_a_pause_is_scaled_back(tmp_path: Path):
    bindir = _install_stubs(tmp_path)
    stub = bindir / "stub"
    stub.write_text(
        stub.read_text().replace(
            'case "$tool" in\n  docker)',
            'if [[ " $* " == *" get pods -l app.kubernetes.io/name=worker "* ]]; then echo worker-0; exit 0; fi\n'
            'case "$tool" in\n  docker)',
        )
    )
    env = _env(tmp_path, bindir, {**SAME, "PYDANTICOS_DEPLOY_MODE": "auto", "PYDANTICOS_WORKER_STOP_TIMEOUT": "0"})
    proc = _run("up.sh", env, ["--secrets-env", str(_secrets_env(tmp_path))], timeout=60)
    log = _log(env)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "scale statefulset/worker --replicas=1" in log
    assert "set image" not in log and API_DOWN not in log


def test_a_failed_api_rollout_with_the_same_layout_puts_everything_back(tmp_path: Path):
    proc, log = _up(tmp_path, {**SAME, "STUB_FAIL_ONCE": "rollout status deployment/api"})
    assert proc.returncode != 0
    for line in (PREVIOUS_WORKER, PREVIOUS_API, PREVIOUS_STUDIO):
        assert line in log
    assert API_DOWN not in log
    assert "Service was restored" in proc.stderr


def test_workers_that_ran_a_changed_layout_stay_when_a_later_rollout_fails(tmp_path: Path):
    proc, log = _up(tmp_path, {**PATCHED, "STUB_FAIL_ONCE": "rollout status deployment/api"})
    assert proc.returncode != 0
    assert PREVIOUS_WORKER not in log
    assert PREVIOUS_API in log and PREVIOUS_STUDIO in log
    assert "The new workers ran with a changed workflow layout" in proc.stderr
    assert "Restored statefulset/worker to 1 replicas with the NEW image." in proc.stderr


def test_changed_workers_that_never_became_ready_are_put_back(tmp_path: Path):
    proc, log = _up(tmp_path, {**PATCHED, "STUB_FAIL_ONCE": "rollout status statefulset/worker"})
    assert proc.returncode != 0
    assert PREVIOUS_WORKER in log
    assert PREVIOUS_API not in log
    assert "rendered-apps" not in log


def test_a_migrated_database_in_a_pause_rolls_the_whole_new_release_out(tmp_path: Path):
    proc, log = _up(
        tmp_path, {**SAME, "STUB_SCHEMA_ADVANCES": "1", "STUB_FAIL_ONCE": "rollout status statefulset/worker"}
    )
    assert proc.returncode != 0
    assert "set image" not in log
    assert "the new images stay; fix forward" in proc.stderr
    # The API of the previous release could not restart on this schema: the new one is applied.
    _at(log, "pydanticos-rendered-apps.", _at(log, "delete job migrate --ignore-not-found --cascade=foreground"))
    assert API_DOWN not in log


def test_a_broken_pooler_in_a_pause_restarts_the_api_onto_postgres(tmp_path: Path):
    proc, log = _up(tmp_path, {**SAME, "STUB_FAIL_ONCE": "rollout status deployment/pgbouncer"})
    assert proc.returncode != 0
    assert "patch job migrate" not in log
    patched = _at(log, "patch configmap pydanticos-config")
    _at(log, "rollout restart deployment/api", patched)
    assert API_DOWN not in log


@pytest.mark.parametrize("name", ["api", "studio"])
def test_the_web_pods_roll_over_without_a_gap(name: str):
    deployment = next(d for d in kustomize_docs() if d["kind"] == "Deployment" and d["metadata"]["name"] == name)
    assert deployment["spec"]["strategy"] == {
        "type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0},
    }
    pod = deployment["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert "readinessProbe" in container
    wait = int(container["lifecycle"]["preStop"]["exec"]["command"][1])
    assert 0 < wait < pod["terminationGracePeriodSeconds"]
