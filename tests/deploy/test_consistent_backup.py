"""The physical (one point in time, every database) backup of the backup job, and its off-site copy."""

from __future__ import annotations

import os
import tarfile
from pathlib import Path

import pytest

from kustomize_util import kustomize_docs
from test_backup_job import PG_BASEBACKUP_STUB, _bins, _env, _retain, _run

SECRET = "PGSUPER_never_in_logs_31"


def _calls_env(tmp: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    bindir = _bins(tmp)
    dump = bindir / "pg_dump"
    dump.write_text(
        dump.read_text().replace("#!/bin/sh\n", '#!/bin/sh\nprintf "pg_dump %s\\n" "$*" >>"$STUB_CALLS"\n', 1)
    )
    return _env(tmp, bindir, {"STUB_CALLS": str(tmp / "calls"), "POSTGRES_PASSWORD": SECRET, **(extra or {})})


def _clusters(tmp: Path) -> list[Path]:
    return sorted((tmp / "backups").glob("cluster-*.tar"))


def _leftovers(tmp: Path) -> list[str]:
    return [p.name for p in (tmp / "backups").iterdir() if ".partial" in p.name]


def test_the_whole_cluster_is_published_as_one_archive_with_its_wal(tmp_path: Path):
    proc = _run(_calls_env(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    [archive] = _clusters(tmp_path)
    with tarfile.open(archive) as tar:
        assert sorted(tar.getnames()) == ["backup_manifest", "base.tar.gz", "pg_wal.tar.gz"]
    assert archive.stat().st_mode & 0o077 == 0
    assert _leftovers(tmp_path) == []
    call = next(line for line in (tmp_path / "calls").read_text().splitlines() if line.startswith("pg_basebackup"))
    # The WAL of the whole copy travels with it: without it the copy is not consistent.
    assert "--wal-method=stream" in call and "--format=tar" in call and "--username=eap_admin" in call
    assert SECRET not in proc.stdout + proc.stderr + (tmp_path / "calls").read_text()


def test_the_dbos_dump_is_taken_before_the_application_dump(tmp_path: Path):
    # The logical dumps are two snapshots. This order keeps the side-effect ledger (eap_app) at least as new as the
    # DBOS checkpoints.
    assert _run(_calls_env(tmp_path)).returncode == 0
    dumps = [line for line in (tmp_path / "calls").read_text().splitlines() if line.startswith("pg_dump")]
    assert ["--dbname=eap_dbos" in dumps[0], "--dbname=eap_app" in dumps[1]] == [True, True]


@pytest.mark.parametrize("fault", ["STUB_BASEBACKUP_FAIL", "STUB_BASEBACKUP_CORRUPT", "STUB_BASEBACKUP_TABLESPACE"])
def test_an_incomplete_cluster_backup_is_not_published_and_fails_the_job(tmp_path: Path, fault: str):
    proc = _run(_env(tmp_path, _bins(tmp_path), {fault: "1"}))
    assert proc.returncode != 0
    assert _clusters(tmp_path) == []
    assert _leftovers(tmp_path) == []
    # The logical dumps were published before it.
    assert len(list((tmp_path / "backups").glob("*.dump"))) == 2


def test_retention_keeps_the_newest_listable_cluster_archive(tmp_path: Path):
    backup = tmp_path / "backups"
    backup.mkdir()
    old, keep = backup / "cluster-20260101T031700Z.tar", backup / "cluster-20260102T031700Z.tar"
    broken = backup / "cluster-20260103T031700Z.tar"
    member = tmp_path / "base.tar.gz"
    member.write_bytes(b"x")
    for path in (old, keep):
        with tarfile.open(path, "w") as tar:
            for name in ("base.tar.gz", "pg_wal.tar.gz", "backup_manifest"):
                tar.add(member, arcname=name)
    broken.write_bytes(b"not a tar")
    stale = backup / "cluster-20260101T031700Z.tar.dead-pod.partial.d"
    stale.mkdir()
    (stale / "base.tar.gz").write_bytes(b"half")
    for path in (old, keep, broken, stale / "base.tar.gz", stale):
        os.utime(path, (0, 0))
    proc = _retain(tmp_path, "1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert keep.exists()
    assert not old.exists() and not broken.exists() and not stale.exists()


def test_the_backup_job_has_the_replication_password():
    cron = next(d for d in kustomize_docs() if d["kind"] == "CronJob" and d["metadata"]["name"] == "postgres-backup")
    pod = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    containers = {c["name"]: c for c in pod.get("initContainers", []) + pod["containers"]}
    env = {e["name"]: e for e in containers["pg-dump"]["env"]}
    assert env["POSTGRES_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "pydanticos-secrets", "key": "POSTGRES_PASSWORD"
    }


