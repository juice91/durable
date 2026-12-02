"""The platform's namespace is a parameter: a second instance runs in its own namespace of the same cluster.

`deploy/scripts/lib.sh` renders the committed manifests (the default instance's) for `PYDANTICOS_NAMESPACE` or
`--namespace`. With the default nothing changes, byte for byte; with another name no namespace of the default instance
and no cluster-scoped name of it is left (deploy/k8s/README.md, "A second instance in another namespace").
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from conftest import DEPLOY_DIR, K8S_DIR, REPO_ROOT, SCRIPTS_DIR
from test_scripts import _env, _install_stubs, _log, _run, _secrets_env

OTHER = "other-co"
CLUSTER_SCOPED = {
    "Namespace",
    "ClusterRole",
    "ClusterRoleBinding",
    "ValidatingAdmissionPolicy",
    "ValidatingAdmissionPolicyBinding",
}
requires_tunnel = pytest.mark.skipif(
    not (SCRIPTS_DIR / "tunnel.sh").exists(), reason="tunnel.sh belongs to the private deployment repository"
)


def _kustomize(directory: Path) -> str:
    return subprocess.run(["kubectl", "kustomize", str(directory)], check=True, capture_output=True, text=True).stdout


def _render(directory: Path, *args: str, env: dict[str, str] | None = None) -> str:
    """`kubectl kustomize DIRECTORY` through lib.sh's rewrite, exactly as up.sh pipes it."""
    script = (
        'source "$1/lib.sh" "${@:3}"; kubectl kustomize "$2" | namespace_rewrite | namespace_rewrite_instance'
    )
    proc = subprocess.run(
        ["bash", "-c", script, "render", str(SCRIPTS_DIR), str(directory), *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _docs(text: str) -> list[dict]:
    return [d for d in yaml.safe_load_all(text) if d]


def _manifest_dirs() -> list[Path]:
    return [K8S_DIR, K8S_DIR / "iam"]


# ---- the default is unchanged ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("directory", _manifest_dirs(), ids=lambda p: p.name)
def test_the_default_namespace_renders_the_committed_manifests_byte_for_byte(directory: Path):
    committed = _kustomize(directory)
    assert _render(directory) == committed
    assert _render(directory, "--namespace", "pydanticos") == committed
    assert _render(directory, "--namespace=pydanticos") == committed


def test_the_default_render_is_the_same_with_the_environment_variable(monkeypatch: pytest.MonkeyPatch):
    import os

    env = {**os.environ, "PYDANTICOS_NAMESPACE": "pydanticos"}
    assert _render(K8S_DIR, env=env) == _kustomize(K8S_DIR)


# ---- another namespace -----------------------------------------------------------------------------------------------


def test_another_namespace_leaves_no_reference_to_the_default_one():
    text = _render(K8S_DIR, "--namespace", OTHER)
    refs = []
    for number, line in enumerate(text.splitlines(), 1):
        if re.search(r"namespace: pydanticos\s*$|\.pydanticos\.svc|serviceaccount:pydanticos:|metadata\.name: pydanticos\s*$", line):
            refs.append((number, line))
        if re.match(r"^  name: pydanticos\s*$", line):
            refs.append((number, line))
    assert refs == []
    for doc in _docs(text):
        namespace = doc["metadata"].get("namespace")
        assert namespace in (None, OTHER), (doc["kind"], doc["metadata"]["name"], namespace)
    namespaces = [d["metadata"]["name"] for d in _docs(text) if d["kind"] == "Namespace"]
    assert namespaces == [OTHER]


def test_another_namespace_follows_into_the_service_addresses():
    text = _render(K8S_DIR, "--namespace", OTHER)
    assert f"EAP_DATABASE_POOLER: pgbouncer.{OTHER}.svc.cluster.local:6432" in text
    assert f"value: postgres.{OTHER}.svc.cluster.local" in text
    configmap = next(d for d in _docs(text) if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "pydanticos-config")
    assert configmap["data"]["EAP_MCP_PLATFORM_NAMESPACE"] == OTHER
    default = next(d for d in _docs(_kustomize(K8S_DIR)) if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "pydanticos-config")
    assert "EAP_MCP_PLATFORM_NAMESPACE" not in default["data"]  # unset: the default instance


def test_the_iam_network_policies_still_admit_only_the_default_namespace():
    """The identity services are the default instance's: another instance renders none of them (up.sh deploys them
    only for the default), and rendering their policies for it would not change who is admitted."""
    text = _render(K8S_DIR / "iam")
    assert "kubernetes.io/metadata.name: pydanticos" in text


def test_cluster_scoped_names_are_unique_per_instance():
    default = {(d["kind"], d["metadata"]["name"]) for d in _docs(_kustomize(K8S_DIR)) if d["kind"] in CLUSTER_SCOPED}
    other = {(d["kind"], d["metadata"]["name"]) for d in _docs(_render(K8S_DIR, "--namespace", OTHER)) if d["kind"] in CLUSTER_SCOPED}
    third = {(d["kind"], d["metadata"]["name"]) for d in _docs(_render(K8S_DIR, "--namespace", "third")) if d["kind"] in CLUSTER_SCOPED}
    assert {kind for kind, _ in default} == CLUSTER_SCOPED  # nothing cluster-scoped escapes this test
    assert default.isdisjoint(other) and default.isdisjoint(third) and other.isdisjoint(third)
    assert {name for _, name in other if _ != "Namespace"} == {
        f"{OTHER}-mcp-tenant",
        f"{OTHER}-mcp-tenant-read",
        f"{OTHER}-mcp-tenant-admin",
        f"{OTHER}-mcp-tenant-names",
    }


def test_the_admission_policy_and_the_role_bindings_follow_the_instance():
    docs = _docs(_render(K8S_DIR, "--namespace", OTHER))
    policy = next(d for d in docs if d["kind"] == "ValidatingAdmissionPolicy")
    expressions = " ".join(v["expression"] for v in policy["spec"]["validations"])
    assert f"startsWith('mcp-{OTHER}-tenant-')" in expressions
    assert "'mcp-tenant-'" not in expressions
    assert f"{OTHER}-mcp-tenant-read" in expressions and "pydanticos-mcp-tenant" not in expressions
    users = policy["spec"]["matchConditions"][0]["expression"]
    assert f"system:serviceaccount:{OTHER}:pydanticos-mcp-worker" in users
    assert policy["metadata"]["name"] == f"{OTHER}-mcp-tenant-names"
    binding = next(d for d in docs if d["kind"] == "ValidatingAdmissionPolicyBinding")
    assert binding["spec"]["policyName"] == f"{OTHER}-mcp-tenant-names"
    crb = next(d for d in docs if d["kind"] == "ClusterRoleBinding")
    assert crb["roleRef"]["name"] == f"{OTHER}-mcp-tenant-admin"
    assert {s["namespace"] for s in crb["subjects"]} == {OTHER}
    admin = next(d for d in docs if d["kind"] == "ClusterRole" and d["metadata"]["name"] == f"{OTHER}-mcp-tenant-admin")
    bind = next(r for r in admin["rules"] if r.get("verbs") == ["bind"])
    assert bind["resourceNames"] == [f"{OTHER}-mcp-tenant", f"{OTHER}-mcp-tenant-read"]


def test_product_and_namespaced_names_are_kept():
    """Images, the Secret and ConfigMap names and the ServiceAccounts are product or namespaced names: unchanged."""
    other = _render(K8S_DIR, "--namespace", OTHER)
    default = _kustomize(K8S_DIR)
    for kept in ("pydanticos-python", "pydanticos-studio", "pydanticos-secrets", "pydanticos-config", "pydanticos-mcp-worker", "pydanticos-mcp-api"):
        assert default.count(kept) == other.count(kept), kept


def test_the_loopback_ports_follow_the_tunnel_ports(monkeypatch: pytest.MonkeyPatch):
    import os

    env = {**os.environ, "PYDANTICOS_STUDIO_PORT": "23000", "PYDANTICOS_API_PORT": "28000"}
    text = _render(K8S_DIR, "--namespace", OTHER, env=env)
    assert "EAP_CORS_LOOPBACK_ORIGINS: http://127.0.0.1:23000,http://localhost:23000" in text
    assert "http://127.0.0.1:28000" in text
    assert ":13000" not in text and ":18000" not in text


@pytest.mark.parametrize(
    "name",
    ["Pydanticos2", "has_underscore", "-lead", "trail-", "a" * 31, "iam", "default", "kube-system", "kube-foo", "mcp-x", "external-secrets", ""],
)
def test_unusable_namespaces_are_refused(name: str):
    proc = subprocess.run(
        ["bash", "-c", 'source "$1/lib.sh" --namespace "$2"; echo reached', "x", str(SCRIPTS_DIR), name],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0 and "reached" not in proc.stdout, proc.stdout + proc.stderr
    assert "Refusing" in proc.stderr or "Missing" in proc.stderr


def test_a_tenant_namespace_of_the_longest_instance_is_still_a_namespace_name():
    longest = "a" * 30
    assert len(f"mcp-{longest}-tenant-" + "0" * 12) <= 63


# ---- the scripts ----------------------------------------------------------------------------------------------------


def _up_other(tmp: Path, *flags: str, extra: dict[str, str] | None = None):
    env = _env(
        tmp,
        _install_stubs(tmp),
        {
            "PYDANTICOS_RENDER_OUT": str(tmp / "render.yaml"),
            "PYDANTICOS_BACKUP_DIR": str(tmp / "pydanticos-data" / f"backups-{OTHER}"),
            **(extra or {}),
        },
    )
    proc = _run("up.sh", env, ["--namespace", OTHER, "--secrets-env", str(_secrets_env(tmp)), *flags], timeout=60)
    return proc, env


def test_up_sh_deploys_into_the_given_namespace_and_leaves_the_default_one_alone(tmp_path: Path):
    proc, env = _up_other(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = _log(env)
    assert f"-n {OTHER} scale statefulset/worker" in log or f"-n {OTHER} scale deployment/api" in log
    assert not re.search(r"(?:^|\s)-n pydanticos\b", log), "a command ran in the default namespace"
    assert not re.search(r"(?:^|\s)-n iam\b", log), "the shared identity namespace was touched"
    assert "iam/namespace.yaml" not in log
    rendered = (tmp_path / "render.yaml").read_text()
    assert not re.search(r"namespace: pydanticos\s*$", rendered, re.M)
    assert f"namespace: {OTHER}" in rendered


def test_up_sh_reads_the_namespace_from_the_environment_too(tmp_path: Path):
    proc, env = _up_other(tmp_path, extra={"PYDANTICOS_NAMESPACE": "viaenv"})
    # The flag wins over the variable.
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert f"-n {OTHER} " in _log(env) and "-n viaenv " not in _log(env)
    tmp2 = tmp_path / "second"
    tmp2.mkdir()
    env2 = _env(
        tmp2,
        _install_stubs(tmp2),
        {
            "PYDANTICOS_NAMESPACE": "viaenv",
            "PYDANTICOS_BACKUP_DIR": str(tmp2 / "pydanticos-data" / "backups-viaenv"),
        },
    )
    proc2 = _run("up.sh", env2, ["--secrets-env", str(_secrets_env(tmp2))], timeout=60)
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    assert "-n viaenv " in _log(env2) and not re.search(r"(?:^|\s)-n pydanticos\b", _log(env2))


def test_up_sh_default_namespace_is_unchanged(tmp_path: Path):
    env = _env(tmp_path, _install_stubs(tmp_path), {"PYDANTICOS_RENDER_OUT": str(tmp_path / "render.yaml")})
    proc = _run("up.sh", env, ["--secrets-env", str(_secrets_env(tmp_path))], timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = _log(env)
    assert "-n pydanticos scale deployment/api" in log
    assert "iam/namespace.yaml" in log
    assert "namespace: other" not in (tmp_path / "render.yaml").read_text()


def test_up_sh_refuses_a_second_instance_without_its_own_backup_folder(tmp_path: Path):
    env = _env(tmp_path, _install_stubs(tmp_path))
    proc = _run("up.sh", env, ["--namespace", OTHER, "--secrets-env", str(_secrets_env(tmp_path))], timeout=60)
    assert proc.returncode == 64
    assert "PYDANTICOS_BACKUP_DIR" in proc.stderr
    assert "scale" not in _log(env)


def test_up_sh_refuses_the_identity_fields_for_a_second_instance(tmp_path: Path):
    tmp = tmp_path
    env = _env(tmp, _install_stubs(tmp), {"PYDANTICOS_BACKUP_DIR": str(tmp / "pydanticos-data" / "backups-x")})
    secrets = _secrets_env(tmp)
    secrets.write_text(secrets.read_text() + "OPENFGA_DB_PASSWORD=openfgadbpass0123456\nOPENFGA_PRESHARED_KEY=presharedkey0123456789\n")
    proc = _run("up.sh", env, ["--namespace", OTHER, "--secrets-env", str(secrets)], timeout=60)
    assert proc.returncode == 1
    assert "belong to the first instance" in proc.stderr
    assert "scale" not in _log(env)




def test_up_sh_refuses_an_unusable_namespace_before_touching_anything(tmp_path: Path):
    env = _env(tmp_path, _install_stubs(tmp_path))
    proc = _run("up.sh", env, ["--namespace", "iam", "--secrets-env", str(_secrets_env(tmp_path))], timeout=60)
    assert proc.returncode == 64
    assert "reserved" in proc.stderr
    assert _log(env) == ""


def test_down_status_and_workers_honour_the_namespace(tmp_path: Path):
    env = _env(tmp_path, _install_stubs(tmp_path))
    assert _run("down.sh", env, ["--namespace", OTHER]).returncode == 0
    assert _run("status.sh", env, ["--namespace", OTHER]).returncode == 0
    log = _log(env)
    assert f"-n {OTHER} scale" in log and f"-n {OTHER} get pods" in log
    assert not re.search(r"(?:^|\s)-n pydanticos\b", log)
    env2 = _env(tmp_path, _install_stubs(tmp_path), {"PYDANTICOS_NAMESPACE": "viaenv"})
    assert _run("status.sh", env2).returncode == 0
    assert "-n viaenv get pods" in _log(env2)


def test_destroy_sh_of_a_second_instance_deletes_only_that_instance(tmp_path: Path):
    env = _env(tmp_path, _install_stubs(tmp_path))
    cancelled = _run("destroy.sh", env, ["--namespace", OTHER], stdin="pydanticos\n")
    assert cancelled.returncode != 0 and "delete" not in _log(env)
    confirmed = _run("destroy.sh", env, ["--namespace", OTHER], stdin=f"{OTHER}\n")
    assert confirmed.returncode == 0, confirmed.stdout + confirmed.stderr
    log = _log(env)
    assert "colima delete" not in log
    assert f"delete namespace {OTHER} " in log
    for kind, name in (
        ("clusterrolebinding", f"{OTHER}-mcp-tenant-admin"),
        ("validatingadmissionpolicy", f"{OTHER}-mcp-tenant-names"),
    ):
        assert f"delete {kind} {name}" in log
    assert "delete namespace pydanticos" not in log and "iam" not in log.replace("--ignore-not-found", "")


@requires_tunnel
def test_tunnel_sh_uses_its_own_ports_and_namespace(tmp_path: Path):
    ports = {"PYDANTICOS_STUDIO_PORT": "23000", "PYDANTICOS_API_PORT": "28000", "PYDANTICOS_GRAFANA_PORT": "23002"}
    env = _env(tmp_path, _install_stubs(tmp_path), {"PYDANTICOS_TUNNEL_ONCE": "1", **ports})
    proc = _run("tunnel.sh", env, ["deploy-host", "--namespace", OTHER], timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = _log(env)
    assert re.findall(r"-L\s+127\.0\.0\.1:(\d+):127\.0\.0\.1:\1\b", log) == ["23000", "28000", "23002"], log
    assert f"-n '{OTHER}' port-forward" in log and "-n 'pydanticos'" not in log
    assert f"^kubectl --context colima-pydanticos -n {OTHER} port-forward" in log  # only this instance's stale forwards
    assert "svc/studio 23000:3000" in log and "svc/api 28000:8000" in log and "svc/lgtm 23002:3000" in log


@requires_tunnel
def test_tunnel_sh_refuses_the_default_ports_for_a_second_instance(tmp_path: Path):
    env = _env(tmp_path, _install_stubs(tmp_path), {"PYDANTICOS_TUNNEL_ONCE": "1"})
    proc = _run("tunnel.sh", env, ["deploy-host", "--namespace", OTHER], timeout=30)
    assert proc.returncode == 64 and "own local ports" in proc.stderr
    assert _log(env) == ""


def test_no_script_hard_codes_the_namespace_any_more():
    offenders = []
    for path in sorted(SCRIPTS_DIR.glob("*.sh")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            code = line.split("#", 1)[0]
            if re.search(r"(?:^|\s)NAMESPACE=pydanticos\b|-n pydanticos\b|-n '?pydanticos'?(?:\s|$)", code):
                offenders.append(f"{path.name}:{number}")
    assert offenders == []


def test_the_studio_image_needs_no_rebuild_per_namespace():
    dockerfile = (DEPLOY_DIR / "docker" / "studio.Dockerfile").read_text()
    assert "svc.cluster.local" not in dockerfile
    assert "ARG EAP_API_INTERNAL_URL=http://api:8000" in dockerfile
    assert REPO_ROOT.joinpath("apps/studio/next.config.ts").read_text().count("EAP_API_INTERNAL_URL") >= 1


def test_the_attachments_bucket_can_differ_per_instance():
    import os

    env = {**os.environ, "PYDANTICOS_BLOB_S3_BUCKET": "other-attachments"}
    text = _render(K8S_DIR, "--namespace", OTHER, env=env)
    assert "EAP_BLOB_S3_BUCKET: other-attachments" in text and "pydanticos-attachments" not in text
    bad = subprocess.run(
        ["bash", "-c", 'source "$1/lib.sh"; echo x | namespace_rewrite', "x", str(SCRIPTS_DIR)],
        env={**os.environ, "PYDANTICOS_BLOB_S3_BUCKET": "Bad Bucket|"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 64 and "not a bucket name" in bad.stderr


def test_the_manifests_and_the_runtime_name_the_same_tenant_namespaces():
    from eap_mcp_runtime import k8s_models as m

    policy = next(d for d in _docs(_render(K8S_DIR, "--namespace", OTHER)) if d["kind"] == "ValidatingAdmissionPolicy")
    expressions = " ".join(v["expression"] for v in policy["spec"]["validations"])
    assert f"startsWith('{m.namespace_prefix(OTHER)}')" in expressions
    assert m.tenant_role_name(OTHER) in expressions
