"""After a successful rollout up.sh removes old images of its own and keeps the running version and two before it.

deploy/scripts/image-cleanup.sh, stubbed docker and kubectl (fake_bin.sh): the stubs print the cluster's workload objects
in the form the script's jsonpath asks for, and the images of each name.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from test_scripts import REPO_ROOT, _env, _install_stubs, _log, _run, _secrets_env

SHA = subprocess.check_output(["git", "-C", str(REPO_ROOT), "rev-parse", "--short=12", "HEAD"], text=True).strip()
PYTHON, STUDIO = "pydanticos-python", "pydanticos-studio"
NS = "pydanticos"
# Versions, oldest first.
V1, V2, V3, V4, V5 = (f"{n}{n}{n}{n}{n}{n}{n}{n}{n}{n}{n}{n}" for n in "12345")


def _row(kind: str, name: str, images: str, *, ns: str = NS, owner: str = "", revision: int | str = "") -> str:
    return f"{kind}|{ns}|{name}|{owner}|{revision}|{images}     "


def _history(deployment: str, image: str, tags: list[str], *, ns: str = NS) -> list[str]:
    """A Deployment that runs tags[-1], with one ReplicaSet per tag; revisions rise along the list."""
    rows = [_row("Deployment", deployment, f"{image}:{tags[-1]}", ns=ns)]
    rows += [
        _row("ReplicaSet", f"{deployment}-{n}", f"{image}:{tag}", ns=ns, owner=deployment, revision=n)
        for n, tag in enumerate(tags, start=1)
    ]
    return rows


def _cluster(python: list[str], studio: list[str], *extra: str) -> list[str]:
    return [*_history("api", PYTHON, python), *_history("studio", STUDIO, studio), *extra]


def _images(tmp: Path, name: str, tags: list[str]) -> None:
    """The images of `name` in the VM; `tags` oldest build first."""
    lines = [f"{tag} 2026-01-{day:02d} 10:00:00 +0800 CST\n" for day, tag in enumerate(tags, start=1)]
    (tmp / f"images_{name}").write_text("".join(lines))


def _up(tmp: Path, rows: list[str], images: dict[str, list[str]], extra: dict[str, str] | None = None):
    env = _env(tmp, _install_stubs(tmp), extra)
    (tmp / "cluster_objects").write_text("".join(f"{row}\n" for row in rows))
    for name, tags in images.items():
        _images(tmp, name, tags)
    proc = _run("up.sh", env, ["--secrets-env", str(_secrets_env(tmp))], timeout=60)
    return proc, _log(env)


def _removed(log: str) -> set[str]:
    return {line.split(" image rm ", 1)[1] for line in log.splitlines() if " image rm " in line}


def _refs(name: str, *tags: str) -> set[str]:
    return {f"{name}:{tag}" for tag in tags}


def test_keeps_the_running_version_and_the_two_that_ran_before_it(tmp_path: Path):
    python = [V1, V2, V3, V4, SHA]
    studio = [V1, V2, V3, V4, SHA]
    proc, log = _up(tmp_path, _cluster(python, studio), {PYTHON: python, STUDIO: studio})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == _refs(PYTHON, V1, V2) | _refs(STUDIO, V1, V2)
    assert f"kept    {PYTHON}:{SHA} (running)" in proc.stdout
    assert f"kept    {PYTHON}:{V4} (ran before)" in proc.stdout
    assert f"kept    {PYTHON}:{V3} (ran before)" in proc.stdout
    assert f"removed {PYTHON}:{V1}" in proc.stdout
    assert "by build date" not in proc.stdout
    # By name and tag, never forced, and no prune of images.
    assert "image rm -f" not in log and "image rm --force" not in log
    assert "image prune" not in log and "system prune" not in log and "volume" not in log
    assert "Free space before: host" in proc.stdout and "VM 40 GB" in proc.stdout
    assert "Free space after: host" in proc.stdout


def test_the_clean_up_is_the_last_step(tmp_path: Path):
    python = [V1, V2, V3, SHA]
    proc, log = _up(tmp_path, _cluster(python, python), {PYTHON: python, STUDIO: python})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    first_removal = log.index(" image rm ")
    for needle in ("rollout status deployment/studio", "rollout status deployment/api", "builder prune"):
        assert log.rindex(needle) < first_removal, needle
    assert proc.stdout.index(f"Deployed {PYTHON}:{SHA}") < proc.stdout.index(f"removed {PYTHON}:{V1}")


def test_the_order_is_the_clusters_not_the_build_date(tmp_path: Path):
    """A build from cache keeps an old creation date."""
    python = [V1, V2, V3, SHA]
    built = [V3, V2, V1, SHA]
    proc, log = _up(tmp_path, _cluster(python, python), {PYTHON: built, STUDIO: built})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == _refs(PYTHON, V1) | _refs(STUDIO, V1)


def test_a_rollback_followed_by_a_deploy_keeps_what_ran_last(tmp_path: Path):
    # V1, V2, V3 ran, then V2 was put back (its ReplicaSet takes the newest revision), then this deploy.
    def rows(deployment: str, image: str) -> list[str]:
        revisions = {V1: 1, V3: 3, V2: 4, SHA: 5}
        return [_row("Deployment", deployment, f"{image}:{SHA}")] + [
            _row("ReplicaSet", f"{deployment}-{tag}", f"{image}:{tag}", owner=deployment, revision=n)
            for tag, n in revisions.items()
        ]

    built = [V1, V2, V3, SHA]
    proc, log = _up(tmp_path, rows("api", PYTHON) + rows("studio", STUDIO), {PYTHON: built, STUDIO: built})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == _refs(PYTHON, V1) | _refs(STUDIO, V1)


def test_a_first_deploy_removes_nothing(tmp_path: Path):
    proc, log = _up(tmp_path, _cluster([SHA], [SHA]), {PYTHON: [SHA], STUDIO: [SHA]})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == set()
    assert f"kept    {PYTHON}:{SHA} (running)" in proc.stdout
    assert "Warning" not in proc.stdout


def test_fewer_than_two_earlier_versions_are_filled_up_by_build_date(tmp_path: Path):
    built = [V1, V2, V3, V4, SHA]
    # The cluster knows one earlier API version (V1) and no earlier Studio version.
    proc, log = _up(tmp_path, _cluster([V1, SHA], [SHA]), {PYTHON: built, STUDIO: built})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == _refs(PYTHON, V2, V3) | _refs(STUDIO, V1, V2)
    assert f"kept    {PYTHON}:{V1} (ran before)" in proc.stdout
    assert f"kept    {PYTHON}:{V4} (by build date: the cluster knows fewer than 2 earlier versions)" in proc.stdout
    assert f"kept    {STUDIO}:{V3} (by build date: the cluster knows fewer than 2 earlier versions)" in proc.stdout


def test_revisions_that_only_changed_settings_count_as_one_version(tmp_path: Path):
    built = [V1, V2, V3, SHA]
    proc, log = _up(tmp_path, _cluster([V1, V2, V3, V3, SHA, SHA], [V1, V2, V3, SHA]), {PYTHON: built, STUDIO: built})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == _refs(PYTHON, V1) | _refs(STUDIO, V1)


def test_a_rebuild_of_the_running_commit_keeps_two_earlier_versions(tmp_path: Path):
    # Same tag again: no new revision, the newest one already names this commit.
    built = [V1, V2, V3, SHA]
    proc, log = _up(tmp_path, _cluster([V1, V2, V3, SHA], [V1, V2, V3, SHA]), {PYTHON: built, STUDIO: built},
                    {"STUB_CURRENT_VERSION": ""})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == _refs(PYTHON, V1) | _refs(STUDIO, V1)
    assert proc.stdout.count(f"kept    {PYTHON}:{SHA}") == 1


def test_an_image_any_workload_names_stays(tmp_path: Path):
    built = [V1, V2, V3, V4, V5, SHA]
    history = [V3, V4, V5, SHA]
    named = [
        # Only a CronJob, in another namespace, with the registry prefix Kubernetes may write.
        _row("CronJob", "nightly", f"docker.io/library/{PYTHON}:{V1}", ns="other"),
        # An older worker version that still has runs, and an init container.
        _row("StatefulSet", "worker-old", f"{PYTHON}:{V2} busybox:1 "),
        _row("Pod", "one-off", f"busybox:1 {STUDIO}:{V1}", ns="default"),
        _row("Job", "restore", f"{STUDIO}:{V2}"),
    ]
    proc, log = _up(tmp_path, _cluster(history, history, *named), {PYTHON: built, STUDIO: built})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # V3 is the third version back: nothing names it. The older ones are named, so they stay.
    assert _removed(log) == _refs(PYTHON, V3) | _refs(STUDIO, V3)
    assert f"kept    {PYTHON}:{V1} (named by CronJob other/nightly)" in proc.stdout
    assert f"kept    {PYTHON}:{V2} (named by StatefulSet {NS}/worker-old)" in proc.stdout


def test_a_second_installations_versions_stay_too(tmp_path: Path):
    built = [V1, V2, V3, V4, V5, SHA]
    mine = [V4, V5, SHA]
    other = _history("api", PYTHON, [V1, V2, V3], ns="staging")
    proc, log = _up(tmp_path, _cluster(mine, mine, *other), {PYTHON: built, STUDIO: built})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == _refs(STUDIO, V1, V2, V3)


def test_only_this_scripts_own_images_are_touched(tmp_path: Path):
    history = [V3, V4, SHA]
    built = ["dev", "<none>", V1, V3, V4, SHA]
    proc, log = _up(tmp_path, _cluster(history, history), {PYTHON: built, STUDIO: built,
                    "pydanticos-mcp-runner-node": [V1, V2], "pydanticos-mcp-runner-python": [V1, V2]})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == _refs(PYTHON, V1) | _refs(STUDIO, V1)
    listed = {line.split()[-1] for line in log.splitlines() if " image ls " in line}
    assert listed == {PYTHON, STUDIO}


def test_an_unreadable_cluster_list_removes_nothing(tmp_path: Path):
    built = [V1, V2, V3, SHA]
    proc, log = _up(tmp_path, _cluster(built, built), {PYTHON: built, STUDIO: built}, {"STUB_CLUSTER_FAIL": "1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == set()
    assert "Warning: old images were not removed" in proc.stderr
    assert f"Deployed {PYTHON}:{SHA}" in proc.stdout


def test_an_empty_or_incomplete_list_removes_nothing(tmp_path: Path):
    built = [V1, V2, V3, SHA]
    incomplete = {
        "empty": [],
        # Studio's Deployment does not name what was just deployed.
        "no studio": _history("api", PYTHON, built),
        # No ReplicaSet of the API at all: the history would be guessed.
        "no replicasets": [_row("Deployment", "api", f"{PYTHON}:{SHA}"), *_history("studio", STUDIO, built)],
        "old version": _cluster(built, [V1, V2, V3]),
    }
    for name, rows in incomplete.items():
        tmp = tmp_path / name.replace(" ", "-")
        tmp.mkdir()
        proc, log = _up(tmp, rows, {PYTHON: built, STUDIO: built})
        assert proc.returncode == 0, name + proc.stdout + proc.stderr
        assert _removed(log) == set(), name
        assert "Warning: old images were not removed" in proc.stderr, name


def test_an_unlistable_image_store_is_a_warning(tmp_path: Path):
    built = [V1, V2, V3, SHA]
    proc, log = _up(tmp_path, _cluster(built, built), {}, {"STUB_IMAGE_LS_FAIL": "1"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == set()
    assert "Warning" in proc.stderr


def test_a_refused_removal_is_reported_and_the_rest_still_happens(tmp_path: Path):
    built = [V1, V2, V3, V4, SHA]
    proc, log = _up(tmp_path, _cluster(built, built), {PYTHON: built, STUDIO: built},
                    {"STUB_RMI_REFUSE": f"{PYTHON}:{V1}"})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _removed(log) == _refs(PYTHON, V1, V2) | _refs(STUDIO, V1, V2)
    assert f"Warning: {PYTHON}:{V1} stays, Docker refused to remove it: Error response from daemon: conflict" in proc.stderr
    assert f"removed {PYTHON}:{V1}" not in proc.stdout
    assert f"removed {PYTHON}:{V2}" in proc.stdout


def test_a_failed_rollout_removes_nothing(tmp_path: Path):
    built = [V1, V2, V3, V4, SHA]
    proc, log = _up(tmp_path, _cluster(built, built), {PYTHON: built, STUDIO: built},
                    {"STUB_FAIL_ONCE": "rollout status deployment/studio"})
    assert proc.returncode != 0
    assert _removed(log) == set() and " image ls " not in log


def test_a_refused_deploy_removes_nothing(tmp_path: Path):
    built = [V1, V2, V3, V4, SHA]
    proc, log = _up(tmp_path, _cluster(built, built), {PYTHON: built, STUDIO: built},
                    {"STUB_RESTORE_MARKER": "1"})
    assert proc.returncode != 0
    assert _removed(log) == set() and " image ls " not in log
