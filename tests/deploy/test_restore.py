"""deploy/scripts/restore.sh against a fake kubectl that keeps the cluster's state: what is scaled to 0, which marker
exists, whether the quiesce Job succeeded. Nothing here reaches a cluster."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from kustomize_util import kustomize_docs

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "deploy" / "scripts" / "restore.sh"
IMAGE = "pydanticos-python:abc123"

FAKE_KUBECTL = f"#!{sys.executable}\n" + r'''
import json, os, sys
from pathlib import Path

root = Path(os.environ["FAKE_STATE"])
state = json.loads((root / "state.json").read_text())
args = sys.argv[1:]
namespace = "default"
while args and args[0] in ("--context", "-n"):
    if args[0] == "-n":
        namespace = args[1]
    args = args[2:]
stdin = sys.stdin.buffer.read() if ("-i" in args or args[-1:] == ["-"]) else b""
line = f"{namespace} " + " ".join(args)
with (root / "calls.log").open("a") as log:
    log.write(line.replace("\n", "\\n") + "\n")

def save():
    (root / "state.json").write_text(json.dumps(state))

def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)

if os.environ.get("FAKE_FAIL") and os.environ["FAKE_FAIL"] in line:
    fail("fake failure")
verb, rest = args[0], args[1:]
text = " ".join(rest)
replicas = state["replicas"]
if verb == "get":
    kind = rest[0]
    if kind == "configmap":
        value = state["configmaps"].get(rest[1])
        if value is not None:
            if "data.workloads" in text:
                print(value["workloads"], end="")
            else:
                print(f"configmap/{rest[1]}")
    elif kind == "statefulsets":
        for key in replicas:
            if key.startswith(f"{namespace}:statefulset/"):
                print("statefulset.apps/" + key.split("/")[1])
    elif kind == "pods":
        app = text.split("app.kubernetes.io/name=")[1].split()[0]
        if app == "postgres-backup":
            print(os.environ.get("FAKE_BACKUP_PODS", ""), end="")
        elif app in ("api", "worker"):
            for key, count in replicas.items():
                name = key.split("/")[1]
                if key.startswith(namespace) and name.split("-")[0] == app and (count or os.environ.get("FAKE_STUCK") == app):
                    print(f"pod/{name}-0")
    elif kind == "pod":
        if rest[1] == "postgres-0" and replicas["pydanticos:statefulset/postgres"]:
            print("pod/postgres-0")
    elif kind == "job":
        print(os.environ.get("FAKE_JOB", "1 "), end="")
    elif "jsonpath={.spec.template.spec.containers[0].image}" in text:
        print(os.environ.get("FAKE_IMAGE", "''' + IMAGE + r'''"), end="")
    elif "jsonpath={.spec.replicas}" in text:
        key = f"{namespace}:{rest[0]}"
        if key in replicas:
            print(replicas[key], end="")
elif verb == "scale":
    count = int(next(a for a in rest if a.startswith("--replicas=")).split("=")[1])
    for target in (a for a in rest if "/" in a and not a.startswith("-")):
        replicas[f"{namespace}:{target}"] = count
    save()
elif verb == "create" and rest[0] == "configmap":
    name = rest[1]
    if name in state["configmaps"]:
        fail("already exists")
    state["configmaps"][name] = {a.split("=", 2)[1]: a.split("=", 2)[2] for a in rest if a.startswith("--from-literal=")}
    save()
elif verb == "delete" and rest[0] == "configmap":
    state["configmaps"].pop(rest[1], None)
    save()
elif verb == "apply":
    with (root / "applied.yaml").open("ab") as f:
        f.write(b"---\n" + stdin)
elif verb == "logs":
    print('{"quiesced": true, "counts": {"runs_flagged": 2}}')
elif verb == "exec":
    if "pg_restore --list" in text:
        if os.environ.get("FAKE_LIST_REJECT") and os.environ["FAKE_LIST_REJECT"].encode() in stdin:
            sys.exit(1)
    elif "postgres-restore" in text:
        (root / "streamed.tar").write_bytes(stdin)
'''


class Cluster:
    def __init__(self, tmp: Path, replicas: dict[str, int] | None = None):
        self.root = tmp / "cluster"
        self.root.mkdir()
        self.tmp = tmp
        self.write({
            "configmaps": {},
            "replicas": replicas or {
                "pydanticos:deployment/api": 2, "pydanticos:deployment/studio": 1,
                "pydanticos:statefulset/worker": 3, "pydanticos:statefulset/worker-0123456789ab": 1,
                "pydanticos:statefulset/postgres": 1,
                "iam:deployment/zitadel": 1, "iam:deployment/openfga": 0,
            },
        })
        bindir = tmp / "bin"
        bindir.mkdir()
        (bindir / "kubectl").write_text(FAKE_KUBECTL)
        (bindir / "docker").write_text(
            f"#!/bin/sh\necho unix://{os.environ['HOME']}/.colima/pydanticos/docker.sock\n"
        )
        for path in bindir.iterdir():
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        self.bindir = bindir

    def write(self, state: dict) -> None:
        (self.root / "state.json").write_text(json.dumps(state))

    @property
    def state(self) -> dict:
        return json.loads((self.root / "state.json").read_text())

    @property
    def replicas(self) -> dict[str, int]:
        return self.state["replicas"]

    @property
    def calls(self) -> list[str]:
        log = self.root / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def index(self, needle: str, start: int = 0) -> int:
        for i in range(start, len(self.calls)):
            if needle in self.calls[i]:
                return i
        raise AssertionError(f"no call with {needle!r} after {start}:\n" + "\n".join(self.calls))

    def run(self, *args: str, stdin: str = "restore\n", **env: str) -> subprocess.CompletedProcess[str]:
        environment = {
            **os.environ,
            "PATH": f"{self.bindir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_STATE": str(self.root),
            "PYDANTICOS_DATA_DIR": str(self.tmp / "data"),
            "PYDANTICOS_RESTORE_POLL": "0",
            **env,
        }
        return subprocess.run(
            ["bash", str(SCRIPT), *args], cwd=REPO_ROOT, env=environment, input=stdin, text=True,
            capture_output=True, check=False, timeout=60,
        )


def _dumps(tmp: Path) -> list[str]:
    app, dbos = tmp / "eap_app.dump", tmp / "eap_dbos.dump"
    app.write_bytes(b"app-dump-bytes")
    dbos.write_bytes(b"dbos-dump-bytes")
    return ["--app", str(app), "--dbos", str(dbos)]


def _archive(path: Path, members=("base.tar.gz", "pg_wal.tar.gz", "backup_manifest")) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    member = path.parent / "member"
    member.write_bytes(b"x")
    with tarfile.open(path, "w") as tar:
        for name in members:
            tar.add(member, arcname=name)
    member.unlink()
    return path


def _ok(proc: subprocess.CompletedProcess[str]) -> None:
    assert proc.returncode == 0, proc.stdout + proc.stderr


def _workers(cluster: Cluster) -> dict[str, int]:
    return {k: v for k, v in cluster.replicas.items() if "statefulset/worker" in k}


# --------------------------------------------------------------------------- the logical restore


def test_nothing_runs_without_the_typed_confirmation(tmp_path: Path):
    cluster, args = Cluster(tmp_path), _dumps(tmp_path)
    proc = cluster.run(*args, stdin="nope\n")
    assert proc.returncode != 0
    assert not any("scale" in c or "pg_restore" in c or "create" in c for c in cluster.calls)
    assert (tmp_path / "eap_app.dump").read_bytes() == b"app-dump-bytes"


def test_every_writer_stops_before_the_restore_and_the_quiesce_precedes_any_start(tmp_path: Path):
    cluster, args = Cluster(tmp_path), _dumps(tmp_path)
    proc = cluster.run(*args)
    _ok(proc)
    marked = cluster.index("create configmap restore-in-progress")
    stopped = max(cluster.index(f"{name} --replicas=0") for name in
                  ("deployment/api", "statefulset/worker", "statefulset/worker-0123456789ab"))
    restored = cluster.index("pg_restore --clean")
    quiesced = cluster.index("get job restore-quiesce", restored)
    api = cluster.index("scale deployment/api --replicas=2", quiesced)
    assert marked < stopped < restored < quiesced < api
    assert sum("pg_restore --clean" in c for c in cluster.calls) == 2
    # No worker is started by a restore: that is the release's step.
    assert set(_workers(cluster).values()) == {0}
    assert not any("statefulset/worker" in c and "--replicas=0" not in c and " scale " in c for c in cluster.calls)
    assert cluster.replicas["pydanticos:deployment/api"] == 2
    assert "restore-in-progress" in cluster.state["configmaps"]
    assert "deploy-in-progress" not in cluster.state["configmaps"]
    assert "restore.sh release" in proc.stdout
    [report] = (tmp_path / "data" / "backups").glob("restore-report-*.log")
    assert '"runs_flagged": 2' in report.read_text()
    assert report.stat().st_mode & 0o077 == 0


def test_the_restore_keeps_the_owners_in_the_dump(tmp_path: Path):
    # --no-owner made eap_admin the owner of every table, and the application got "permission denied".
    cluster = Cluster(tmp_path)
    _ok(cluster.run(*_dumps(tmp_path)))
    restores = [c for c in cluster.calls if "pg_restore --clean" in c]
    assert restores and all("--no-owner" not in c for c in restores)


def test_the_quiesce_job_migrates_then_quiesces_with_the_running_image(tmp_path: Path):
    cluster = Cluster(tmp_path)
    _ok(cluster.run(*_dumps(tmp_path)))
    jobs = [d for d in yaml.safe_load_all((cluster.root / "applied.yaml").read_text()) if d and d["kind"] == "Job"]
    [job] = jobs
    pod = job["spec"]["template"]
    assert pod["metadata"]["labels"]["app.kubernetes.io/name"] == "migrate"  # the NetworkPolicy to Postgres
    assert job["spec"]["backoffLimit"] == 0
    [container] = pod["spec"]["containers"]
    assert container["image"] == IMAGE
    command = " ".join(container["command"] + container["args"])
    assert command.index("eap-entrypoint migrate") < command.index("eap_worker.restore_quiesce enter")
    assert {e["name"] for e in container["env"]} >= {"EAP_DATABASE_URL", "EAP_DBOS_URL"}


@pytest.mark.parametrize("job", ["0 1", " "])
def test_a_failed_or_unfinished_quiesce_leaves_the_platform_down(tmp_path: Path, job: str):
    cluster = Cluster(tmp_path)
    proc = cluster.run(*_dumps(tmp_path), FAKE_JOB=job, PYDANTICOS_RESTORE_TIMEOUT="0")
    assert proc.returncode != 0
    assert set(_workers(cluster).values()) == {0}
    assert cluster.replicas["pydanticos:deployment/api"] == 0
    assert "restore-in-progress" in cluster.state["configmaps"]
    assert "restore.sh quiesce" in proc.stderr


def test_the_quiesce_can_be_run_again_and_remembers_what_ran_before(tmp_path: Path):
    cluster = Cluster(tmp_path)
    assert cluster.run(*_dumps(tmp_path), FAKE_JOB="0 1").returncode != 0
    _ok(cluster.run("quiesce", stdin=""))
    assert cluster.replicas["pydanticos:deployment/api"] == 2
    _ok(cluster.run("release", stdin="release\n"))
    assert _workers(cluster) == {
        "pydanticos:statefulset/worker": 3, "pydanticos:statefulset/worker-0123456789ab": 1,
    }


def test_a_worker_that_does_not_stop_blocks_the_restore(tmp_path: Path):
    cluster = Cluster(tmp_path)
    proc = cluster.run(*_dumps(tmp_path), FAKE_STUCK="worker", PYDANTICOS_RESTORE_TIMEOUT="0")
    assert proc.returncode != 0
    assert not any("pg_restore --clean" in c for c in cluster.calls)


def test_a_running_backup_job_blocks_the_restore_before_anything_stops(tmp_path: Path):
    cluster = Cluster(tmp_path)
    proc = cluster.run(*_dumps(tmp_path), FAKE_BACKUP_PODS="postgres-backup-1 Running")
    assert proc.returncode != 0
    assert "postgres-backup-1" in proc.stderr
    assert not any(" scale " in c or "pg_restore --clean" in c for c in cluster.calls)


def test_no_image_to_quiesce_with_stops_before_anything_changes(tmp_path: Path):
    cluster = Cluster(tmp_path)
    proc = cluster.run(*_dumps(tmp_path), FAKE_IMAGE="")
    assert proc.returncode != 0
    assert "up.sh" in proc.stderr
    assert not any(" scale " in c or "pg_restore --clean" in c for c in cluster.calls)


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [("empty.dump", b"", "Refusing an empty dump"), ("x.dump.partial", b"x", "Refusing a partial dump")],
)
def test_empty_and_partial_dumps_are_refused(tmp_path: Path, name: str, content: bytes, message: str):
    cluster = Cluster(tmp_path)
    bad, good = tmp_path / name, tmp_path / "good.dump"
    bad.write_bytes(content)
    good.write_bytes(b"dbos")
    proc = cluster.run("--app", str(bad), "--dbos", str(good))
    assert proc.returncode != 0 and message in proc.stderr
    assert not any("pg_restore" in c for c in cluster.calls)
    assert bad.read_bytes() == content


def test_a_dump_pg_restore_cannot_list_is_refused(tmp_path: Path):
    cluster, args = Cluster(tmp_path), _dumps(tmp_path)
    proc = cluster.run(*args, FAKE_LIST_REJECT="app-dump")
    assert proc.returncode != 0
    assert "Refusing a dump pg_restore cannot list" in proc.stderr
    assert not any("pg_restore --clean" in c or " scale " in c for c in cluster.calls)


def test_latest_skips_empty_partial_and_unlistable_dumps(tmp_path: Path):
    backup = tmp_path / "data" / "backups"
    backup.mkdir(parents=True)
    (tmp_path / "data").chmod(0o700)
    for db, valid in (("eap_app", b"app-valid"), ("eap_dbos", b"dbos-valid")):
        (backup / f"{db}-20261115T191626Z.dump").write_bytes(valid)
        (backup / f"{db}-20261115T191700Z.dump.partial").write_bytes(b"partial")
        (backup / f"{db}-20261115T191701Z.dump").write_bytes(b"NOT-A-DUMP")
        (backup / f"{db}-20261115T191702Z.dump").write_bytes(b"")
    cluster = Cluster(tmp_path)
    proc = cluster.run("--app", "latest", "--dbos", "latest", FAKE_LIST_REJECT="NOT-A-DUMP")
    _ok(proc)
    assert "eap_app-20261115T191626Z.dump" in proc.stdout and "eap_dbos-20261115T191626Z.dump" in proc.stdout
    assert "Skipping empty dump" in proc.stderr and "Skipping dump pg_restore cannot list" in proc.stderr


# --------------------------------------------------------------------------- the physical restore


def test_a_cluster_restore_replaces_the_data_with_postgres_stopped_then_quiesces(tmp_path: Path):
    cluster = Cluster(tmp_path)
    archive = _archive(tmp_path / "cluster-20261129T031700Z.tar")
    proc = cluster.run("--cluster", str(archive))
    _ok(proc)
    workers = cluster.index("statefulset/worker --replicas=0")
    iam = cluster.index("iam scale deployment/zitadel --replicas=0")
    postgres = cluster.index("scale statefulset/postgres --replicas=0")
    streamed = cluster.index("exec -i postgres-restore")
    deleted = cluster.index("delete pod postgres-restore", streamed)
    back = cluster.index("scale statefulset/postgres --replicas=1", deleted)
    quiesced = cluster.index("get job restore-quiesce", back)
    assert max(workers, iam) < postgres < streamed < deleted < back < quiesced
    assert (cluster.root / "streamed.tar").read_bytes() == archive.read_bytes()
    assert cluster.replicas["iam:deployment/zitadel"] == 1 and cluster.replicas["iam:deployment/openfga"] == 0
    assert set(_workers(cluster).values()) == {0}
    pods = [d for d in yaml.safe_load_all((cluster.root / "applied.yaml").read_text()) if d and d["kind"] == "Pod"]
    [volume] = pods[0]["spec"]["volumes"]
    assert volume["persistentVolumeClaim"]["claimName"] == "data-postgres-0"
    postgres_set = next(d for d in kustomize_docs() if d["kind"] == "StatefulSet" and d["metadata"]["name"] == "postgres")
    assert pods[0]["spec"]["containers"][0]["image"] == postgres_set["spec"]["template"]["spec"]["containers"][0]["image"]


def test_a_failed_unpack_leaves_postgres_stopped_and_removes_the_helper_pod(tmp_path: Path):
    cluster = Cluster(tmp_path)
    archive = _archive(tmp_path / "cluster-20261129T031700Z.tar")
    proc = cluster.run("--cluster", str(archive), FAKE_FAIL="exec -i postgres-restore")
    assert proc.returncode != 0
    assert cluster.replicas["pydanticos:statefulset/postgres"] == 0
    cluster.index("delete pod postgres-restore")
    assert not any("restore-quiesce" in c for c in cluster.calls)
    assert "restore-in-progress" in cluster.state["configmaps"]


def test_an_incomplete_archive_is_refused_and_latest_takes_the_newest_complete_one(tmp_path: Path):
    backup = tmp_path / "data" / "backups"
    good = _archive(backup / "cluster-20261128T031700Z.tar")
    bad = _archive(backup / "cluster-20261129T031700Z.tar", members=("base.tar.gz",))
    (tmp_path / "data").chmod(0o700)
    cluster = Cluster(tmp_path)
    refused = cluster.run("--cluster", str(bad))
    assert refused.returncode != 0 and "incomplete" in refused.stderr
    assert cluster.calls == [] or not any(" scale " in c for c in cluster.calls)
    proc = cluster.run("--cluster", "latest")
    _ok(proc)
    assert (cluster.root / "streamed.tar").read_bytes() == good.read_bytes()


# --------------------------------------------------------------------------- release and status


def test_release_needs_its_own_confirmation(tmp_path: Path):
    cluster = Cluster(tmp_path)
    _ok(cluster.run(*_dumps(tmp_path)))
    proc = cluster.run("release", stdin="yes\n")
    assert proc.returncode != 0
    assert "restore-in-progress" in cluster.state["configmaps"]
    assert set(_workers(cluster).values()) == {0}


def test_release_opens_the_database_before_it_starts_the_workers(tmp_path: Path):
    cluster = Cluster(tmp_path)
    _ok(cluster.run(*_dumps(tmp_path)))
    start = len(cluster.calls)
    proc = cluster.run("release", "--keep-schedules-paused", stdin="release\n")
    _ok(proc)
    released = cluster.index("get job restore-quiesce", start)
    workers = cluster.index("scale statefulset/worker --replicas=3", start)
    assert released < workers
    assert "release --keep-schedules-paused" in (cluster.root / "applied.yaml").read_text()
    assert "restore-in-progress" not in cluster.state["configmaps"]
    assert "up.sh" in proc.stdout


def test_a_failed_release_starts_no_worker(tmp_path: Path):
    cluster = Cluster(tmp_path)
    _ok(cluster.run(*_dumps(tmp_path)))
    proc = cluster.run("release", stdin="release\n", FAKE_JOB="0 1")
    assert proc.returncode != 0
    assert set(_workers(cluster).values()) == {0}
    assert "restore-in-progress" in cluster.state["configmaps"]


def test_release_after_down_sh_still_starts_a_worker(tmp_path: Path):
    cluster = Cluster(tmp_path, {
        "pydanticos:deployment/api": 0, "pydanticos:deployment/studio": 0, "pydanticos:statefulset/worker": 0,
        "pydanticos:statefulset/postgres": 1,
    })
    _ok(cluster.run(*_dumps(tmp_path)))
    assert cluster.replicas["pydanticos:deployment/api"] == 1  # read-only, to look
    _ok(cluster.run("release", stdin="release\n"))
    assert cluster.replicas["pydanticos:statefulset/worker"] == 1


def test_status_prints_the_report(tmp_path: Path):
    cluster = Cluster(tmp_path)
    proc = cluster.run("status", stdin="")
    _ok(proc)
    assert '"quiesced": true' in proc.stdout
    assert not any(" scale " in c for c in cluster.calls)


@pytest.mark.parametrize("args", [[], ["--app", "x"], ["--cluster", "x", "--app", "y"], ["quiesce", "--skip"]])
def test_other_arguments_print_the_usage(tmp_path: Path, args: list[str]):
    proc = Cluster(tmp_path).run(*args)
    assert proc.returncode == 64
    assert "Usage:" in proc.stderr


# --------------------------------------------------------------------------- up.sh


def _up(tmp_path: Path, **extra: str) -> tuple[subprocess.CompletedProcess[str], str]:
    from test_scripts import _env, _install_stubs, _log, _run, _secrets_env

    env = _env(tmp_path, _install_stubs(tmp_path), extra)
    proc = _run("up.sh", env, ["--secrets-env", str(_secrets_env(tmp_path))], timeout=60)
    return proc, _log(env)


def test_up_sh_refuses_to_deploy_while_a_restore_is_in_progress(tmp_path: Path):
    proc, log = _up(tmp_path, STUB_RESTORE_MARKER="1")
    assert proc.returncode != 0
    assert "restore.sh release" in proc.stderr
    assert " scale " not in log and " apply " not in log


def test_up_sh_stops_when_it_cannot_tell(tmp_path: Path):
    proc, log = _up(tmp_path, STUB_FAIL_SUBSTRING="configmap restore-in-progress")
    assert proc.returncode != 0
    assert " scale " not in log and " apply " not in log


def test_up_sh_lets_the_backup_job_replicate_before_it_migrates(tmp_path: Path):
    proc, log = _up(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert log.index("host replication") < log.index("get job migrate")
