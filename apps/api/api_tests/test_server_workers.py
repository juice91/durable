"""How many API processes one pod runs (`EAP_API_WORKERS`, eap_api.server_workers)."""

from __future__ import annotations

import pytest

from eap_api import server_workers


def cgroup_v2(root, content: str):
    (root / "cpu.max").write_text(content)
    return root


@pytest.mark.parametrize(
    ("cpu_max", "expected"),
    [
        ("200000 100000\n", 2),  # a limit of 2 CPUs
        ("50000 100000\n", 1),  # half a CPU still serves
        ("350000 100000\n", 3),
        ("3200000 100000\n", 4),  # a large limit stops at the default's cap
    ],
)
def test_the_default_follows_the_cpu_limit(tmp_path, cpu_max, expected):
    assert server_workers.api_workers({}, cgroup_root=cgroup_v2(tmp_path, cpu_max), cpus=64) == expected


def test_the_default_reads_a_cgroup_v1_limit(tmp_path):
    (tmp_path / "cpu").mkdir()
    (tmp_path / "cpu" / "cpu.cfs_quota_us").write_text("300000\n")
    (tmp_path / "cpu" / "cpu.cfs_period_us").write_text("100000\n")
    assert server_workers.api_workers({}, cgroup_root=tmp_path, cpus=64) == 3


@pytest.mark.parametrize(("cpus", "expected"), [(1, 1), (2, 2), (64, 2), (None, 1)])
def test_without_a_limit_the_default_stays_small(tmp_path, cpus, expected):
    for root in (tmp_path, cgroup_v2(tmp_path, "max 100000\n")):
        assert server_workers.api_workers({}, cgroup_root=root, cpus=cpus) == expected


def test_the_setting_wins_over_the_limit(tmp_path):
    root = cgroup_v2(tmp_path, "100000 100000\n")
    assert server_workers.api_workers({"EAP_API_WORKERS": " 6 "}, cgroup_root=root, cpus=1) == 6
    assert server_workers.api_workers({"EAP_API_WORKERS": ""}, cgroup_root=root, cpus=8) == 1


@pytest.mark.parametrize("value", ["0", "-1", "two", "2.5", "33"])
def test_a_malformed_setting_refuses_to_start(tmp_path, monkeypatch, capsys, value):
    with pytest.raises(ValueError, match="EAP_API_WORKERS"):
        server_workers.api_workers({"EAP_API_WORKERS": value}, cgroup_root=tmp_path, cpus=4)
    monkeypatch.setenv("EAP_API_WORKERS", value)
    assert server_workers.main() == 78
    printed = capsys.readouterr()
    assert printed.out == "" and "EAP_API_WORKERS" in printed.err


def test_main_prints_only_the_number(monkeypatch, capsys):
    monkeypatch.setenv("EAP_API_WORKERS", "3")
    assert server_workers.main() == 0
    assert capsys.readouterr().out == "3\n"
