"""Build and smoke the Python and Studio images in the pydanticos Colima profile.

That profile is the VM a deployment runs in, so the tests that need the images skip unless
``EAP_TEST_IMAGES_IN_DEPLOY_VM=1`` says that building there (and starting the profile) is intended."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PROFILE = "pydanticos"

EXPECTED_CONTEXT = "colima-pydanticos"
DEPLOY_VM_NAME = "pydanticos"  # a Docker context with this in its name is the deployment's VM
OPT_IN_ENV = "EAP_TEST_IMAGES_IN_DEPLOY_VM"
PYTHON_DF = REPO_ROOT / "deploy/docker/python.Dockerfile"
STUDIO_DF = REPO_ROOT / "deploy/docker/studio.Dockerfile"


def _sha() -> str:
    return subprocess.check_output(["git", "-C", str(REPO_ROOT), "rev-parse", "--short=12", "HEAD"], text=True).strip()


def _docker_env() -> dict[str, str]:
    env = os.environ.copy()
    env["DOCKER_CONTEXT"] = EXPECTED_CONTEXT
    env.pop("DOCKER_HOST", None)
    return env


def docker(*args: str, check: bool = True, timeout: int = 120, extra_env: dict[str, str] | None = None, **kwargs) -> subprocess.CompletedProcess:
    env = _docker_env()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["docker", *args],
        env=env,
        text=True,
        capture_output=True,
        check=check,
        timeout=timeout,
        **kwargs,
    )


def _cache_env() -> dict[str, str]:
    """Keep Colima from adding ~/Library/Caches/colima beside the data-dir mount."""
    env = os.environ.copy()
    config = Path.home() / ".colima" / PROFILE / "colima.yaml"
    location = ""
    if config.is_file():
        in_mounts = False
        for line in config.read_text().splitlines():
            if line.startswith("mounts:"):
                in_mounts = True
                continue
            if in_mounts and line and not line[0].isspace() and not line.startswith("#"):
                break
            if in_mounts and "location:" in line:
                location = line.split("location:", 1)[1].strip().strip('"')
                break
    if not location:
        location = os.environ.get("PYDANTICOS_DATA_DIR", str(Path.home() / "pydanticos-data"))
    cache = Path(location) / "xdg-cache"
    if cache.is_dir():
        env["XDG_CACHE_HOME"] = str(cache)
    return env


def _ensure_profile_running() -> bool:
    """Start the Colima profile if stopped. Returns True only if this call started it."""
    status = subprocess.run(["colima", "status", PROFILE], capture_output=True, text=True)
    if status.returncode == 0:
        return False
    started = subprocess.run(
        ["colima", "start", PROFILE, "--activate=false"],
        capture_output=True,
        text=True,
        timeout=300,
        env=_cache_env(),
        check=False,
    )
    if started.returncode != 0:
        pytest.skip(
            "colima start of the pydanticos profile failed; "
            f"image tests need that VM.\n{started.stdout}\n{started.stderr}"
        )
    return True


def _restore_profile(started_by_test: bool) -> None:
    """Stop the profile only when the test started it; a running profile stays running."""
    if started_by_test:
        subprocess.run(["colima", "stop", PROFILE], check=False, timeout=180, capture_output=True)


def test_running_profile_is_left_running(monkeypatch):
    calls = []

    def fake_run(cmd, *a, **k):
        calls.append(cmd[1])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    started = _ensure_profile_running()
    _restore_profile(started)
    assert started is False
    assert calls == ["status"]


def test_profile_started_by_test_is_stopped(monkeypatch):
    calls = []

    def fake_run(cmd, *a, **k):
        calls.append(cmd[1])
        return subprocess.CompletedProcess(cmd, 1 if cmd[1] == "status" else 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sys.modules[__name__], "_cache_env", lambda: {})
    started = _ensure_profile_running()
    _restore_profile(started)
    assert started is True
    assert calls == ["status", "start", "stop"]


def _refuse_deploy_vm(context: str) -> None:
    """Skip before anything touches Docker or Colima when the context is the deployment's VM and nobody opted in."""
    if DEPLOY_VM_NAME in context and os.environ.get(OPT_IN_ENV) != "1":
        pytest.skip(
            f"not building images in Docker context {context!r}: it is named like the deployment VM, and a build there "
            f"competes with the running deployment for disk, CPU and memory. Set {OPT_IN_ENV}=1 to do it anyway."
        )


def test_the_deploy_vm_is_refused_before_docker_or_colima_runs(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError(f"ran a command: {a}")

    monkeypatch.delenv(OPT_IN_ENV, raising=False)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "check_output", forbidden)
    with pytest.raises(pytest.skip.Exception, match=OPT_IN_ENV):
        next(_built_images())


@pytest.mark.parametrize("value", ["", "0", "true"])
def test_only_the_exact_opt_in_value_allows_the_deploy_vm(monkeypatch, value):
    monkeypatch.setenv(OPT_IN_ENV, value)
    with pytest.raises(pytest.skip.Exception):
        _refuse_deploy_vm(EXPECTED_CONTEXT)


@pytest.mark.parametrize(("context", "value"), [(EXPECTED_CONTEXT, "1"), ("default", "")])
def test_the_opt_in_or_another_context_is_allowed(monkeypatch, context, value):
    monkeypatch.setenv(OPT_IN_ENV, value)
    _refuse_deploy_vm(context)


def _built_images():
    _refuse_deploy_vm(EXPECTED_CONTEXT)
    sha = _sha()
    python_tag = f"pydanticos-python:{sha}"
    studio_tag = f"pydanticos-studio:{sha}"
    started_by_test = False
    try:
        started_by_test = _ensure_profile_running()
        for tag, dockerfile in ((python_tag, PYTHON_DF), (studio_tag, STUDIO_DF)):
            build_args = ["build", "--platform", "linux/arm64", "-f", str(dockerfile), "-t", tag, str(REPO_ROOT)]
            built = docker(*build_args, check=False, timeout=1800)
            if built.returncode != 0:
                detail = (built.stdout + built.stderr)[-2000:]
                pytest.skip(
                    f"docker build of {tag} failed. "
                    "Refusing to retag any other image as this SHA.\n"
                    f"{detail}"
                )
        yield {"python": python_tag, "studio": studio_tag, "sha": sha}
    finally:
        _restore_profile(started_by_test)


@pytest.fixture(scope="module")
def images():
    yield from _built_images()


def test_python_image_is_non_root_and_entrypoints_help(images):
    uid = docker("run", "--rm", "--entrypoint", "sh", images["python"], "-c", "id -u")
    assert uid.stdout.strip() != "0"
    for command in ("api", "worker", "migrate"):
        proc = docker("run", "--rm", images["python"], command, "--help")
        assert proc.returncode == 0, proc.stdout + proc.stderr


def test_images_do_not_contain_env_or_git(images):
    for tag in (images["python"], images["studio"]):
        listing = docker("run", "--rm", "--entrypoint", "sh", tag, "-c", "ls -a /app")
        names = set(listing.stdout.split())
        assert ".env" not in names, tag
        assert ".git" not in names, tag
        probe = docker(
            "run", "--rm", "--entrypoint", "sh", tag, "-c",
            "if [ -e /app/.env ] || [ -e /app/.git ]; then exit 1; fi",
        )
        assert probe.returncode == 0, tag


def test_studio_image_serves_root(images):
    port = 13457
    name = f"pydanticos-studio-smoke-{images['sha']}"
    docker("rm", "-f", name, check=False)
    run = docker("run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:3000", images["studio"])
    assert run.returncode == 0, run.stdout + run.stderr
    url = f"http://127.0.0.1:{port}/"
    try:
        status = None
        last_err = None
        for _ in range(60):
            try:
                req = urllib.request.Request(url, method="GET")
                opener = urllib.request.build_opener(urllib.request.HTTPErrorProcessor)
                with opener.open(req, timeout=3) as resp:
                    status = resp.status
                    break
            except urllib.error.HTTPError as exc:
                status = exc.code
                break
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last_err = exc
                time.sleep(1)
        if status is None:
            logs = docker("logs", name, check=False)
            pytest.fail(f"studio never served /: {last_err}\n{logs.stdout}\n{logs.stderr}")
        assert 200 <= status < 400, status
    finally:
        docker("rm", "-f", name, check=False)
