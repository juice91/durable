"""PgBouncer in front of Postgres (deploy/k8s/pgbouncer.yaml): what runs, who may reach it, what it is configured to
do, and that up.sh checks it before it migrates or starts the API and the worker."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import yaml

from kustomize_util import K8S_DIR, containers, kustomize_docs, pod_spec

REPO_ROOT = Path(__file__).resolve().parents[2]
START_SCRIPT = K8S_DIR / "pgbouncer-start.sh"
UP_SH = REPO_ROOT / "deploy" / "scripts" / "up.sh"


def _doc(kind: str, name: str) -> dict:
    found = [d for d in kustomize_docs() if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, f"{kind}/{name}"
    return found[0]


def _policy(name: str) -> dict:
    return _doc("NetworkPolicy", name)["spec"]


def _names(peers: list[dict]) -> set[str]:
    return {p["podSelector"]["matchLabels"]["app.kubernetes.io/name"] for p in peers}


def test_the_image_is_pinned_by_version_and_digest() -> None:
    image = containers(_doc("Deployment", "pgbouncer"))[0]["image"]

    assert re.fullmatch(r"edoburu/pgbouncer:v\d+\.\d+\.\d+-p\d+@sha256:[0-9a-f]{64}", image), image


def test_it_runs_one_replica_with_the_password_from_the_platform_secret() -> None:
    deployment = _doc("Deployment", "pgbouncer")
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["template"]["metadata"]["annotations"] == {
        "pydanticos.dev/secrets-checksum": "@@CHECKSUM_PGBOUNCER@@"
    }
    container = containers(deployment)[0]
    env = {e["name"]: e for e in container["env"]}
    assert env["EAP_APP_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "pydanticos-secrets", "key": "EAP_APP_DATABASE_PASSWORD",
    }
    assert "envFrom" not in container  # nothing else reaches it
    assert env["PGBOUNCER_UPSTREAM_HOST"]["value"] == "postgres.pydanticos.svc.cluster.local"
    volumes = {v["name"]: v for v in pod_spec(deployment)["volumes"]}
    assert volumes["tmp"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "8Mi"}  # the userlist stays in memory
    assert pod_spec(deployment)["automountServiceAccountToken"] is False


def test_the_service_and_the_address_the_platform_uses() -> None:
    ports = _doc("Service", "pgbouncer")["spec"]["ports"]
    assert [(p["port"], p["targetPort"]) for p in ports] == [(6432, "pgbouncer")]
    config = _doc("ConfigMap", "pydanticos-config")["data"]
    assert config["EAP_DATABASE_POOLER"] == "pgbouncer.pydanticos.svc.cluster.local:6432"


def test_only_the_api_and_the_worker_reach_it_and_it_reaches_only_postgres() -> None:
    ingress = _policy("pgbouncer-ingress")
    assert ingress["podSelector"]["matchLabels"] == {"app.kubernetes.io/name": "pgbouncer"}
    assert len(ingress["ingress"]) == 1
    assert _names(ingress["ingress"][0]["from"]) == {"api", "worker"}
    assert ingress["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 6432}]

    egress = _policy("pgbouncer-clients-egress")
    assert egress["podSelector"]["matchExpressions"][0]["values"] == ["api", "worker"]
    assert _names(egress["egress"][0]["to"]) == {"pgbouncer"}
    assert egress["egress"][0]["ports"] == [{"protocol": "TCP", "port": 6432}]

    selected = _policy("postgres-clients-egress")["podSelector"]["matchExpressions"][0]["values"]
    assert "pgbouncer" in selected


def test_the_api_and_the_worker_keep_their_direct_path_to_postgres() -> None:
    """LISTEN, the DBOS system database and the session settings never go through the pooler."""
    peers = _policy("postgres-ingress")["ingress"][0]["from"]

    assert {"api", "worker"} <= _names(peers)


def _render(tmp_path: Path, password: str) -> tuple[str, str, int]:
    """Run the start script with a stub `pgbouncer`, and return the config, the userlist and the userlist's mode."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "pgbouncer"
    stub.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    stub.chmod(0o755)
    run_dir = tmp_path / "run"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "PGBOUNCER_RUN_DIR": str(run_dir),
        "EAP_APP_DATABASE_PASSWORD": password,
    }
    done = subprocess.run(["sh", str(START_SCRIPT)], env=env, text=True, capture_output=True, timeout=30, check=True)
    assert done.stdout.strip() == str(run_dir / "pgbouncer.ini")  # only the config path on the command line
    assert password not in done.stdout + done.stderr
    userlist = run_dir / "userlist.txt"
    return (run_dir / "pgbouncer.ini").read_text(), userlist.read_text(), stat.S_IMODE(userlist.stat().st_mode)


def test_the_start_script_writes_a_transaction_pool_for_the_application_database(tmp_path) -> None:
    config, userlist, mode = _render(tmp_path, 'fake-"quoted"-$password')

    assert userlist == '"eap_app" "fake-""quoted""-$password"\n'
    assert mode == 0o600
    settings = dict(re.findall(r"^(\S+) = (.*)$", config, re.MULTILINE))
    assert settings["eap_app"] == "host=postgres port=5432 dbname=eap_app"
    assert "eap_dbos" not in config  # the DBOS system database is not pooled
    assert settings["pool_mode"] == "transaction"
    assert settings["auth_type"] == "scram-sha-256"
    assert (settings["listen_port"], settings["default_pool_size"]) == ("6432", "60")
    assert (settings["reserve_pool_size"], settings["max_db_connections"]) == ("10", "70")
    assert settings["max_client_conn"] == "600"
    assert settings["query_wait_timeout"] == "30"  # as long as a pool checkout, not the default 120 s
    assert "fake-" not in config


def test_the_start_script_refuses_to_run_without_a_password(tmp_path) -> None:
    done = subprocess.run(
        ["sh", str(START_SCRIPT)], env={"PATH": os.environ["PATH"], "PGBOUNCER_RUN_DIR": str(tmp_path / "run")},
        text=True, capture_output=True, timeout=30,
    )

    assert done.returncode != 0
    assert "EAP_APP_DATABASE_PASSWORD" in done.stderr


def test_the_pooler_runs_the_start_script_from_its_config_map() -> None:
    deployment = _doc("Deployment", "pgbouncer")
    assert containers(deployment)[0]["command"] == ["sh", "/scripts/pgbouncer-start.sh"]
    script = _doc("ConfigMap", "pgbouncer-script")["data"]
    assert script["pgbouncer-start.sh"] == START_SCRIPT.read_text()


def test_up_sh_checks_the_pooler_before_it_migrates() -> None:
    script = UP_SH.read_text()
    loop = script[script.index('migrate_attempt=1\nwhile true; do'):]

    assert loop.index("statefulset/postgres") < loop.index("pooler_ready") < loop.index("patch job migrate")
    assert loop.index("pooler_ready") < loop.index('scale "statefulset/$target_set" --replicas="$worker_replicas"')


def test_the_migrate_job_and_backups_do_not_depend_on_the_pooler() -> None:
    for kind, name in (("Job", "migrate"), ("CronJob", "postgres-backup")):
        assert "pgbouncer" not in yaml.safe_dump(_doc(kind, name))


def _iam_env_values(path: str) -> str:
    return (K8S_DIR / "iam" / path).read_text()


def test_the_identity_services_connection_caps_are_explicit() -> None:
    """Their share of Postgres max_connections (docs/configuration.md); both are the pinned versions' defaults."""
    assert '{name: OPENFGA_DATASTORE_MAX_OPEN_CONNS, value: "30"}' in _iam_env_values("openfga.yaml")
    assert 'ZITADEL_DATABASE_POSTGRES_MAXOPENCONNS: "10"' in _iam_env_values("zitadel.yaml")
