"""The cluster runs the API's limits shared across processes (docs/expose.md)."""

from __future__ import annotations

from pathlib import Path

import yaml

CONFIGMAP = Path(__file__).resolve().parents[2] / "deploy" / "k8s" / "configmap.yaml"


def test_the_cluster_shares_the_api_limits_across_processes():
    maps = [d for d in yaml.safe_load_all(CONFIGMAP.read_text()) if d and d["metadata"]["name"] == "pydanticos-config"]
    assert maps[0]["data"]["EAP_RATE_LIMIT_BACKEND"] == "shared"
