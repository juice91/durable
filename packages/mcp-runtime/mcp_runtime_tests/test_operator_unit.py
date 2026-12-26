from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest
from eap_mcp_runtime import OperatorRuntime, RuntimeSpec, handle_for
from eap_mcp_runtime import k8s_models as m
from eap_mcp_runtime.operator import PRIVATE_RANGES, mcpserver_doc

from mcp_runtime_tests.fakes import FakeKube

pytestmark = pytest.mark.anyio

TENANT = "tenant-a"
SERVER = str(uuid.UUID("0123456789ab4cde8f01234567890abc"))
CANARY = "s3cr3t-canary-value-9f2"
# What stays in a tenant namespace after its last server is deleted.
TENANT_BASELINE = {"Namespace", "ResourceQuota", "LimitRange", "RoleBinding", "NetworkPolicy"}


def spec(**kw) -> RuntimeSpec:
    base = dict(
        tenant_id=TENANT,
        server_id=SERVER,
        name="Echo",
        image="mcp/everything",
        args=("--flag",),
        env={"LOG_LEVEL": "info"},
        secret_refs={"API_TOKEN": CANARY},
    )
    return RuntimeSpec(**{**base, **kw})


def runtime(api: FakeKube | None = None, **kw) -> tuple[OperatorRuntime, FakeKube]:
    api = api or FakeKube()
    return OperatorRuntime(api, api_server_cidrs=("10.43.0.1/32",), **kw), api


def _proxy_pod(
    name: str,
    generation: int | None = None,
    checksum: str | None = None,
    *,
    ready: bool = True,
    deleting: bool = False,
    waiting: str | None = None,
    phase: str = "Running",
) -> dict:
    """The proxy runner's pod as the operator 0.65.0 creates it: `app=mcpserver`, the two template annotations."""
    annotations = {}
    if generation is not None:
        annotations["toolhive.stacklok.dev/mcpserver-generation"] = str(generation)
    if checksum is not None:
        annotations["toolhive.stacklok.dev/runconfig-checksum"] = checksum
    md: dict = {"name": name, "labels": {"app": "mcpserver"}, "annotations": annotations}
    if deleting:
        md["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    cs: dict = {"name": "toolhive", "state": {"waiting": {"reason": waiting}} if waiting else {}, "lastState": {}}
    conditions = [{"type": "Ready", "status": "True" if ready else "False"}]
    return {"metadata": md, "status": {"phase": phase, "conditions": conditions, "containerStatuses": [cs]}}


def test_names_are_deterministic_and_tenant_scoped() -> None:
    h = handle_for(TENANT, SERVER)
    assert h.namespace == m.namespace_name(TENANT)
    assert h.namespace.startswith("mcp-tenant-") and len(h.namespace) == len("mcp-tenant-") + 12
    assert h.cr_name == "s-0123456789ab"
    assert handle_for("tenant-b", SERVER).namespace != h.namespace


def test_the_default_platform_namespace_keeps_every_name_of_the_first_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(m.PLATFORM_NAMESPACE_ENV, raising=False)
    assert m.platform_namespace() == "pydanticos"
    assert m.namespace_prefix() == "mcp-tenant-"
    assert m.tenant_role_name() == "pydanticos-mcp-tenant"
    assert m.tenant_role_name(read=True) == "pydanticos-mcp-tenant-read"
    # Existing tenant namespaces of the default instance stay valid: the hash and the prefix are as they were.
    assert m.namespace_name("tenant-a") == "mcp-tenant-" + m.namespace_name("tenant-a", "pydanticos")[len("mcp-tenant-"):]
    assert m.namespace_name("tenant-a", "pydanticos") == m.namespace_name("tenant-a")


def test_another_platform_namespace_gets_its_own_tenant_namespaces_and_roles() -> None:
    other = m.namespace_name(TENANT, "other")
    assert other == "mcp-other-tenant-" + m.namespace_name(TENANT)[len("mcp-tenant-"):]
    assert other != m.namespace_name(TENANT)  # the same tenant id does not collide across instances
    assert m.namespace_name(TENANT, "other") != m.namespace_name(TENANT, "another")
    assert m.tenant_role_name("other") == "other-mcp-tenant"
    assert m.tenant_role_name("other", read=True) == "other-mcp-tenant-read"


def test_the_platform_namespace_is_read_from_the_declared_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(m.PLATFORM_NAMESPACE_ENV, "other")
    assert m.platform_namespace() == "other"
    assert handle_for(TENANT, SERVER).namespace == m.namespace_name(TENANT, "other")
    assert handle_for(TENANT, SERVER, "pydanticos").namespace == m.namespace_name(TENANT, "pydanticos")
    monkeypatch.setenv(m.PLATFORM_NAMESPACE_ENV, "  ")
    assert m.platform_namespace() == "pydanticos"  # blank is unset


@pytest.mark.parametrize("name", ["Other", "a_b", "-a", "a-", "a" * 31, "a.b"])
def test_an_unusable_platform_namespace_is_refused(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match=m.PLATFORM_NAMESPACE_ENV):
        m.platform_namespace(name)
    monkeypatch.setenv(m.PLATFORM_NAMESPACE_ENV, name)
    with pytest.raises(ValueError):
        OperatorRuntime(FakeKube(), api_server_cidrs=("10.43.0.1/32",))


def test_the_longest_tenant_namespace_still_fits_a_namespace_name() -> None:
    assert len(m.namespace_name(TENANT, "a" * m.MAX_PLATFORM_NAMESPACE)) <= 63


async def test_a_second_instance_writes_its_own_namespace_and_binds_its_own_cluster_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(m.PLATFORM_NAMESPACE_ENV, "other")
    rt, api = runtime()
    h = await rt.start(spec())
    assert h.namespace == m.namespace_name(TENANT, "other") and h.namespace.startswith("mcp-other-tenant-")
    assert ("Namespace", None, h.namespace) in api.objects
    worker = api.objects[("RoleBinding", h.namespace, "pydanticos-mcp-tenant-worker")]
    assert worker["roleRef"]["name"] == "other-mcp-tenant"
    assert worker["subjects"] == [{"kind": "ServiceAccount", "name": "pydanticos-mcp-worker", "namespace": "other"}]
    assert api.objects[("RoleBinding", h.namespace, "pydanticos-mcp-tenant-api-write")]["roleRef"]["name"] == "other-mcp-tenant"
    policy_text = json.dumps([v for k, v in api.objects.items() if k[0] == "NetworkPolicy"])
    assert '"kubernetes.io/metadata.name": "other"' in policy_text and '"pydanticos"' not in policy_text
    assert rt.endpoint(h).endswith(f".{h.namespace}.svc:8080/mcp")


async def test_an_explicit_platform_namespace_wins_over_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(m.PLATFORM_NAMESPACE_ENV, "other")
    rt, api = runtime(platform_namespace="pydanticos")
    h = await rt.start(spec())
    assert h.namespace == m.namespace_name(TENANT, "pydanticos")
    assert api.objects[("RoleBinding", h.namespace, "pydanticos-mcp-tenant-worker")]["roleRef"]["name"] == "pydanticos-mcp-tenant"


def test_endpoint_follows_the_operator_proxy_service() -> None:
    rt, _ = runtime()
    h = handle_for(TENANT, SERVER)
    assert rt.endpoint(h) == f"http://mcp-s-0123456789ab-proxy.{h.namespace}.svc:8080/mcp"


async def test_start_writes_cr_secret_policy_and_quota() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    kinds = {k[0] for k in api.objects}
    assert kinds == TENANT_BASELINE | {"Secret", "MCPServer"}
    assert ("Namespace", None, h.namespace) in api.objects
    cr = api.objects[("MCPServer", h.namespace, h.cr_name)]
    assert cr["apiVersion"] == "toolhive.stacklok.dev/v1beta1"
    assert cr["spec"]["image"] == "mcp/everything"
    assert cr["spec"]["args"] == ["--flag"]
    assert cr["spec"]["transport"] == "stdio"
    assert cr["spec"]["replicas"] == 1 and cr["spec"]["backendReplicas"] == 1


async def test_secret_values_are_only_in_the_kubernetes_secret() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    cr = api.objects[("MCPServer", h.namespace, h.cr_name)]
    assert cr["spec"]["secrets"] == [
        {"name": m.secret_name(h.cr_name), "key": "API_TOKEN", "targetEnvName": "API_TOKEN"}
    ]
    assert cr["spec"]["env"] == [{"name": "HOME", "value": "/tmp"}, {"name": "LOG_LEVEL", "value": "info"}]
    for key, doc in api.objects.items():
        text = json.dumps(doc)
        if key[0] == "Secret":
            assert doc["stringData"] == {"API_TOKEN": CANARY}
        else:
            assert CANARY not in text, key
    assert CANARY not in repr(spec())


async def test_container_is_locked_down_and_limited() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    pod = api.objects[("MCPServer", h.namespace, h.cr_name)]["spec"]["podTemplateSpec"]["spec"]
    (c,) = pod["containers"]
    assert c["name"] == "mcp"
    sc = c["securityContext"]
    assert sc["runAsNonRoot"] is True and sc["readOnlyRootFilesystem"] is True
    assert sc["allowPrivilegeEscalation"] is False and sc["capabilities"] == {"drop": ["ALL"]}
    assert c["resources"]["limits"]["memory"] and c["resources"]["limits"]["cpu"]
    assert pod["volumes"][0]["emptyDir"]["medium"] == "Memory"
    assert not any(v.get("hostPath") for v in pod["volumes"])


def _env(env: dict[str, str] | None = None, secret_names: tuple[str, ...] = ()) -> list[dict[str, str]]:
    doc = mcpserver_doc(
        "ns", "cr", image="mcp/everything", args=(), env=env or {}, secret_names=secret_names,
        transport="stdio", port=None, display_name="Everything", tenant_id=TENANT, server_id=SERVER,
    )
    return doc["spec"].get("env", [])


def test_the_container_home_is_the_writable_tmp_by_default() -> None:
    assert _env() == [{"name": "HOME", "value": "/tmp"}]


def test_the_servers_own_home_wins_over_the_default() -> None:
    assert _env({"HOME": "/data", "X": "1"}) == [{"name": "HOME", "value": "/data"}, {"name": "X", "value": "1"}]


def test_a_secret_home_gets_no_plain_default() -> None:
    assert _env(secret_names=("HOME",)) == []


async def test_network_policy_isolates_the_pod() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    np = api.objects[("NetworkPolicy", h.namespace, f"{h.cr_name}-isolation")]["spec"]
    assert np["podSelector"] == {"matchLabels": {"toolhive-name": h.cr_name}}
    assert set(np["policyTypes"]) == {"Ingress", "Egress"}
    worker = [r for r in np["ingress"] if r.get("ports")]
    assert len(worker) == 1 and worker[0]["ports"] == [{"protocol": "TCP", "port": 8080}]
    assert worker[0]["from"][0]["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "pydanticos"
    }
    internet = [t for r in np["egress"] for t in r["to"] if t.get("ipBlock", {}).get("cidr") == "0.0.0.0/0"]
    assert internet and set(internet[0]["ipBlock"]["except"]) == set(PRIVATE_RANGES)


async def test_quota_is_per_tenant_namespace() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    hard = api.objects[("ResourceQuota", h.namespace, "mcp-quota")]["spec"]["hard"]
    assert {"pods", "limits.cpu", "limits.memory"} <= set(hard)


async def test_no_secret_object_without_secret_refs() -> None:
    rt, api = runtime()
    await rt.start(spec(secret_refs={}))
    assert "Secret" not in {k[0] for k in api.objects}
    (cr,) = [d for k, d in api.objects.items() if k[0] == "MCPServer"]
    assert "secrets" not in cr["spec"]


async def test_http_transport_sets_the_mcp_port() -> None:
    rt, api = runtime()
    h = await rt.start(spec(transport="streamable-http", port=9000))
    assert api.objects[("MCPServer", h.namespace, h.cr_name)]["spec"]["mcpPort"] == 9000


async def test_start_twice_is_idempotent_and_restarts_a_stopped_server() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    await rt.stop(h)
    cr = api.objects[("MCPServer", h.namespace, h.cr_name)]
    assert cr["spec"]["replicas"] == 0 and cr["spec"]["backendReplicas"] == 0
    assert await rt.start(spec()) == h
    assert api.objects[("MCPServer", h.namespace, h.cr_name)]["spec"]["replicas"] == 1
    assert len([k for k in api.objects if k[0] == "MCPServer"]) == 1


async def test_stop_of_a_missing_server_is_a_noop() -> None:
    rt, _ = runtime()
    await rt.stop(handle_for(TENANT, SERVER))


async def test_status_maps_operator_phases() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    api.pod_status[h.namespace] = [_proxy_pod("a", 1, "c1")]
    assert (await rt.status(h)).state == "starting"  # no status yet
    cr = api.objects[("MCPServer", h.namespace, h.cr_name)]
    for phase, state in [("Pending", "starting"), ("Ready", "running"), ("Failed", "failed"),
                         ("Stopped", "stopped"), ("Terminating", "stopping")]:
        cr["status"] = {"phase": phase, "message": phase.lower()}
        s = await rt.status(h)
        assert (s.state, s.message, s.endpoint) == (state, phase.lower(), rt.endpoint(h))
    await rt.delete(h)
    assert (await rt.status(h)).state == "absent"


async def test_delete_removes_cr_secret_and_policy_and_can_be_rerun() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    await rt.delete(h)
    left = {k[0] for k in api.objects}
    assert left == TENANT_BASELINE
    await rt.delete(h)  # crash recovery: re-running changes nothing and raises nothing


async def test_delete_after_a_crash_between_steps_finishes_the_job() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    del api.objects[("MCPServer", h.namespace, h.cr_name)]  # the first step already ran
    await rt.delete(h)
    assert {k[0] for k in api.objects} == TENANT_BASELINE


async def test_logs_tail_the_backend_pod_only() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    assert await rt.logs(h) == []
    api.pods[h.namespace] = [f"{h.cr_name}-abc", f"{h.cr_name}-0"]
    api.logs[f"{h.cr_name}-0"] = "one\ntwo\nthree"
    assert await rt.logs(h, tail=2) == ["two", "three"]


def test_unknown_phase_falls_back_to_starting() -> None:
    from eap_mcp_runtime.operator import STATE_BY_PHASE

    assert set(STATE_BY_PHASE) == set(m.PHASES)


def test_env_names_lists_plain_and_secret_names() -> None:
    assert spec().env_names == ("LOG_LEVEL", "API_TOKEN")


def _limits(api: FakeKube, h) -> dict:
    (c,) = api.objects[("MCPServer", h.namespace, h.cr_name)]["spec"]["podTemplateSpec"]["spec"]["containers"]
    return c["resources"]


async def test_pod_limits_default_to_one_cpu_and_one_gi(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EAP_MCP_POD_CPU", raising=False)
    monkeypatch.delenv("EAP_MCP_POD_MEMORY", raising=False)
    rt, api = runtime()
    h = await rt.start(spec())
    assert _limits(api, h)["limits"] == {"cpu": "1", "memory": "1Gi"}


async def test_pod_limits_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_MCP_POD_CPU", "2")
    monkeypatch.setenv("EAP_MCP_POD_MEMORY", "512Mi")
    rt, api = runtime()
    h = await rt.start(spec())
    res = _limits(api, h)
    assert res["limits"] == {"cpu": "2", "memory": "512Mi"}
    assert res["requests"]["cpu"] == "50m" and res["requests"]["memory"] == "64Mi"


async def test_requests_never_exceed_a_small_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_MCP_POD_CPU", "20m")
    monkeypatch.setenv("EAP_MCP_POD_MEMORY", "32Mi")
    rt, api = runtime()
    h = await rt.start(spec())
    assert _limits(api, h)["requests"] == {"cpu": "20m", "memory": "32Mi"}


@pytest.mark.parametrize(("var", "bad"), [("EAP_MCP_POD_CPU", "lots"), ("EAP_MCP_POD_MEMORY", "1 gigabyte")])
def test_an_invalid_limit_is_rejected_at_construction(monkeypatch: pytest.MonkeyPatch, var: str, bad: str) -> None:
    monkeypatch.setenv(var, bad)
    with pytest.raises(ValueError, match=var):
        runtime()


async def test_api_server_cidrs_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_MCP_API_SERVER_CIDRS", "10.43.0.1/32, 192.168.5.3/32")
    api = FakeKube()
    rt = OperatorRuntime(api)
    h = await rt.start(spec())
    np = api.objects[("NetworkPolicy", h.namespace, f"{h.cr_name}-proxy-api-server")]["spec"]
    cidrs = [t["ipBlock"]["cidr"] for r in np["egress"] for t in r["to"] if "ipBlock" in t]
    assert "10.43.0.1/32" in cidrs and "192.168.5.3/32" in cidrs


async def test_an_explicit_cidr_argument_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_MCP_API_SERVER_CIDRS", "10.43.0.1/32")
    api = FakeKube()
    rt = OperatorRuntime(api, api_server_cidrs=("172.20.0.5/32",))
    h = await rt.start(spec())
    np = api.objects[("NetworkPolicy", h.namespace, f"{h.cr_name}-proxy-api-server")]["spec"]
    cidrs = [t["ipBlock"]["cidr"] for r in np["egress"] for t in r["to"] if "ipBlock" in t]
    assert "172.20.0.5/32" in cidrs and "10.43.0.1/32" not in cidrs


def test_an_invalid_cidr_in_the_environment_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_MCP_API_SERVER_CIDRS", "not-a-cidr")
    with pytest.raises(ValueError, match="EAP_MCP_API_SERVER_CIDRS"):
        OperatorRuntime(FakeKube())


async def test_pod_never_gets_service_account_token_or_host_access() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    pod = api.objects[("MCPServer", h.namespace, h.cr_name)]["spec"]["podTemplateSpec"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert not any(pod.get(k) for k in ("hostNetwork", "hostPID", "hostIPC"))


# --- Task 5b: RBAC, default deny, API-server egress, tmp size ---------------------------------


def _doc(api: FakeKube, kind: str, namespace: str | None, name: str) -> dict:
    return api.objects[(kind, namespace, name)]


async def test_each_tenant_namespace_gets_rolebindings_for_the_platform_service_accounts() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    worker = _doc(api, "RoleBinding", h.namespace, "pydanticos-mcp-tenant-worker")
    reader = _doc(api, "RoleBinding", h.namespace, "pydanticos-mcp-tenant-api-write")
    assert worker["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "pydanticos-mcp-tenant"}
    assert worker["subjects"] == [{"kind": "ServiceAccount", "name": "pydanticos-mcp-worker", "namespace": "pydanticos"}]
    assert reader["roleRef"]["name"] == "pydanticos-mcp-tenant"  # the API starts and stops runtimes too
    assert reader["subjects"] == [{"kind": "ServiceAccount", "name": "pydanticos-mcp-api", "namespace": "pydanticos"}]


async def test_bindings_exist_before_anything_else_is_written_into_the_namespace() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    order = [c[1] for c in api.calls if c[0] == "apply"]
    assert order[0] == "Namespace" and set(order[1:3]) == {"RoleBinding"}


async def test_namespace_enforces_the_restricted_pod_security_standard() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    labels = _doc(api, "Namespace", None, h.namespace)["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"


async def test_namespace_has_a_default_deny_policy_for_every_pod() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    deny = _doc(api, "NetworkPolicy", h.namespace, "default-deny")["spec"]
    assert deny["podSelector"] == {} and set(deny["policyTypes"]) == {"Ingress", "Egress"}
    assert not deny.get("ingress") and not deny.get("egress")
    applied = [c[1:] for c in api.calls if c[0] == "apply"]
    assert applied.index(("NetworkPolicy", h.namespace, "default-deny")) < applied.index(("MCPServer", h.namespace, h.cr_name))


async def test_default_deny_survives_delete() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    await rt.delete(h)
    assert ("NetworkPolicy", h.namespace, "default-deny") in api.objects


async def test_ingress_on_the_proxy_port_admits_the_worker_and_the_api() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    np = _doc(api, "NetworkPolicy", h.namespace, f"{h.cr_name}-isolation")["spec"]
    (rule,) = [r for r in np["ingress"] if r.get("ports")]
    assert [f["podSelector"]["matchLabels"] for f in rule["from"]] == [
        {"app.kubernetes.io/name": "worker"},
        {"app.kubernetes.io/name": "api"},
    ]
    assert all(f["namespaceSelector"]["matchLabels"] == {"kubernetes.io/metadata.name": "pydanticos"} for f in rule["from"])


async def test_ingress_selectors_are_configurable() -> None:
    api = FakeKube()
    rt = OperatorRuntime(api, api_server_cidrs=(), ingress_labels=[{"a": "b"}])
    h = await rt.start(spec())
    (rule,) = [r for r in _doc(api, "NetworkPolicy", h.namespace, f"{h.cr_name}-isolation")["spec"]["ingress"] if r.get("ports")]
    assert [f["podSelector"]["matchLabels"] for f in rule["from"]] == [{"a": "b"}]


async def test_api_server_egress_is_limited_to_the_proxy_pod_and_to_https_ports() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    main = _doc(api, "NetworkPolicy", h.namespace, f"{h.cr_name}-isolation")["spec"]
    # the backend (and the shared policy) has no rule for the API server at all
    assert not [t for r in main["egress"] for t in r["to"] if t.get("ipBlock", {}).get("cidr") == "10.43.0.1/32"]
    proxy = _doc(api, "NetworkPolicy", h.namespace, f"{h.cr_name}-proxy-api-server")["spec"]
    assert proxy["podSelector"] == {"matchLabels": {"toolhive-name": h.cr_name, "app": "mcpserver"}}
    assert proxy["policyTypes"] == ["Egress"]
    (rule,) = proxy["egress"]
    assert rule["to"] == [{"ipBlock": {"cidr": "10.43.0.1/32"}}]
    assert rule["ports"] == [{"protocol": "TCP", "port": 443}, {"protocol": "TCP", "port": 6443}]


async def test_no_api_server_policy_without_configured_cidrs() -> None:
    api = FakeKube()
    h = await OperatorRuntime(api, api_server_cidrs=()).start(spec())
    assert ("NetworkPolicy", h.namespace, f"{h.cr_name}-proxy-api-server") not in api.objects


async def test_public_egress_excludes_special_purpose_ranges() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    np = _doc(api, "NetworkPolicy", h.namespace, f"{h.cr_name}-isolation")["spec"]
    (internet,) = [t for r in np["egress"] for t in r["to"] if t.get("ipBlock", {}).get("cidr") == "0.0.0.0/0"]
    assert {"0.0.0.0/8", "127.0.0.0/8", "192.0.0.0/24", "198.18.0.0/15", "224.0.0.0/3"} <= set(internet["ipBlock"]["except"])


async def test_delete_removes_the_policy_only_after_the_pods_are_gone() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    api.pods[h.namespace] = [f"{h.cr_name}-0"]
    gone_after = 3
    polls = 0
    real = api.pod_names

    async def pod_names(ns: str, sel: str) -> list[str]:
        nonlocal polls
        polls += 1
        if polls > gone_after:
            api.pods[ns] = []
        return await real(ns, sel)

    api.pod_names = pod_names  # type: ignore[method-assign]
    rt._poll_interval = 0  # noqa: SLF001
    await rt.delete(h)
    deletes = [c[1] for c in api.calls if c[0] == "delete"]
    assert deletes.index("MCPServer") < deletes.index("NetworkPolicy")
    assert polls > gone_after
    assert ("NetworkPolicy", h.namespace, f"{h.cr_name}-isolation") not in api.objects
    assert ("NetworkPolicy", h.namespace, f"{h.cr_name}-proxy-api-server") not in api.objects


async def test_delete_keeps_the_policy_when_the_pods_do_not_go_away() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    api.pods[h.namespace] = [f"{h.cr_name}-0"]
    rt._poll_interval = 0  # noqa: SLF001
    rt._delete_timeout = 0.05  # noqa: SLF001
    with pytest.raises(TimeoutError):
        await rt.delete(h)
    assert ("NetworkPolicy", h.namespace, f"{h.cr_name}-isolation") in api.objects
    api.pods[h.namespace] = []
    await rt.delete(h)  # retry finishes the job
    assert ("NetworkPolicy", h.namespace, f"{h.cr_name}-isolation") not in api.objects


def _tmp_volume(api: FakeKube, h) -> dict:
    pod = api.objects[("MCPServer", h.namespace, h.cr_name)]["spec"]["podTemplateSpec"]["spec"]
    return pod["volumes"][0]["emptyDir"]


async def test_tmp_defaults_to_512mi_memory_backed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EAP_MCP_POD_TMP_SIZE", raising=False)
    monkeypatch.delenv("EAP_MCP_POD_MEMORY", raising=False)
    rt, api = runtime()
    h = await rt.start(spec())
    assert _tmp_volume(api, h) == {"medium": "Memory", "sizeLimit": "512Mi"}


async def test_tmp_size_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_MCP_POD_TMP_SIZE", "256Mi")
    rt, api = runtime()
    h = await rt.start(spec())
    assert _tmp_volume(api, h)["sizeLimit"] == "256Mi"


async def test_default_tmp_shrinks_to_leave_memory_headroom(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EAP_MCP_POD_TMP_SIZE", raising=False)
    monkeypatch.setenv("EAP_MCP_POD_MEMORY", "256Mi")
    rt, api = runtime()
    h = await rt.start(spec())
    assert _tmp_volume(api, h)["sizeLimit"] == "128Mi"


def test_an_explicit_tmp_size_without_memory_headroom_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_MCP_POD_MEMORY", "512Mi")
    monkeypatch.setenv("EAP_MCP_POD_TMP_SIZE", "512Mi")
    with pytest.raises(ValueError, match="EAP_MCP_POD_TMP_SIZE"):
        OperatorRuntime(FakeKube())
    monkeypatch.setenv("EAP_MCP_POD_TMP_SIZE", "lots")
    with pytest.raises(ValueError, match="EAP_MCP_POD_TMP_SIZE"):
        OperatorRuntime(FakeKube())


async def test_api_server_ports_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_MCP_API_SERVER_PORTS", "443, 57345")
    api = FakeKube()
    h = await OperatorRuntime(api, api_server_cidrs=("10.43.0.1/32",)).start(spec())
    (rule,) = api.objects[("NetworkPolicy", h.namespace, f"{h.cr_name}-proxy-api-server")]["spec"]["egress"]
    assert rule["ports"] == [{"protocol": "TCP", "port": 443}, {"protocol": "TCP", "port": 57345}]


def test_an_invalid_api_server_port_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EAP_MCP_API_SERVER_PORTS", "443,https")
    with pytest.raises(ValueError, match="EAP_MCP_API_SERVER_PORTS"):
        OperatorRuntime(FakeKube())


# --- review findings on 19f0703: failed states, generation, timeouts, secret cleanup, redaction ------


def _pod(name: str, waiting: str | None = None, message: str = "", terminated: str | None = None) -> dict:
    cs: dict = {"name": "mcp", "state": {}, "lastState": {}}
    if waiting:
        cs["state"] = {"waiting": {"reason": waiting, "message": message}}
    if terminated:
        cs["lastState"] = {"terminated": {"reason": terminated, "exitCode": 137}}
    return {"metadata": {"name": name}, "status": {"phase": "Pending", "containerStatuses": [cs]}}


@pytest.mark.parametrize(
    "waiting,terminated",
    [("CrashLoopBackOff", None), ("ImagePullBackOff", None), ("ErrImagePull", None),
     ("CreateContainerConfigError", None), (None, "OOMKilled")],
)
async def test_a_pending_server_with_a_broken_pod_is_failed_with_the_reason(waiting, terminated) -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    api.objects[("MCPServer", h.namespace, h.cr_name)]["status"] = {"phase": "Pending", "message": "waiting"}
    api.pod_status[h.namespace] = [_pod(f"{h.cr_name}-0", waiting, "back-off 5m0s restarting", terminated)]
    s = await rt.status(h)
    assert s.state == "failed"
    assert (waiting or terminated) in s.message


async def test_a_pending_server_with_healthy_or_unknown_pods_stays_starting() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    api.objects[("MCPServer", h.namespace, h.cr_name)]["status"] = {"phase": "Pending"}
    api.pod_status[h.namespace] = [_pod(f"{h.cr_name}-0", "ContainerCreating")]
    assert (await rt.status(h)).state == "starting"
    api.pod_status[h.namespace] = []
    assert (await rt.status(h)).state == "starting"


async def test_wait_for_stops_early_on_a_failed_state_and_reports_the_reason() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    api.objects[("MCPServer", h.namespace, h.cr_name)]["status"] = {"phase": "Pending"}
    api.pod_status[h.namespace] = [_pod(f"{h.cr_name}-0", "ImagePullBackOff", "pull access denied")]
    s = await rt.wait_for(h, "running", timeout=30)
    assert s.state == "failed" and "ImagePullBackOff" in s.message


async def test_status_is_starting_until_the_operator_observed_the_latest_generation() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    cr = api.objects[("MCPServer", h.namespace, h.cr_name)]
    cr["metadata"]["generation"] = 3
    api.pod_status[h.namespace] = [_proxy_pod("a", 3, "c1")]
    cr["status"] = {"phase": "Ready", "observedGeneration": 2}
    assert (await rt.status(h)).state == "starting"
    cr["status"]["observedGeneration"] = 3
    assert (await rt.status(h)).state == "running"


async def test_wait_for_is_bounded_even_when_a_status_call_hangs() -> None:
    rt, api = runtime()
    h = await rt.start(spec())

    async def hang(*a, **k):
        await asyncio.sleep(60)

    api.get = hang  # type: ignore[method-assign]
    started = time.monotonic()
    s = await rt.wait_for(h, "running", timeout=0.3)
    assert time.monotonic() - started < 5
    assert s.state == "starting" and "timed out" in s.message


async def test_lightkube_calls_are_bounded_and_the_client_has_explicit_timeouts() -> None:
    import httpx2
    from eap_mcp_runtime import operator as op

    class Hanging:
        async def get(self, *a, **k):
            await asyncio.sleep(60)

    api = op.LightkubeApi(Hanging(), call_timeout=0.2)
    with pytest.raises(TimeoutError):
        await api.get("Secret", "ns", "x")
    t = op.HTTP_TIMEOUT
    assert isinstance(t, httpx2.Timeout)
    assert (t.connect, t.read, t.write, t.pool) == (5, 30, 30, 5)


async def test_start_without_secret_refs_removes_a_secret_left_by_an_earlier_run() -> None:
    rt, api = runtime()
    h = await rt.start(spec())
    assert ("Secret", h.namespace, f"{h.cr_name}-env") in api.objects
    await rt.start(spec(secret_refs={}))
    assert ("Secret", h.namespace, f"{h.cr_name}-env") not in api.objects
    assert "secrets" not in api.objects[("MCPServer", h.namespace, h.cr_name)]["spec"]


async def test_logs_redact_the_secret_values_and_token_like_assignments() -> None:
    rt, api = runtime()
    h = await rt.start(spec(secret_refs={"API_TOKEN": CANARY}))
    api.pods[h.namespace] = [f"{h.cr_name}-0"]
    api.logs[f"{h.cr_name}-0"] = (
        f"using {CANARY} now\nAPI_TOKEN=abc123 ok\nlogin password=hunter2 done\nSecret=x Key=y plain line"
    )
    out = "\n".join(await rt.logs(h))
    assert CANARY not in out and "abc123" not in out and "hunter2" not in out
    assert "Secret=x" not in out and "Key=y" not in out
    assert "plain line" in out and "using" in out


async def test_logs_mask_credential_names_and_flags() -> None:
    rt, api = runtime()
    h = handle_for(TENANT, SERVER)
    api.pods[h.namespace] = [f"{h.cr_name}-0"]
    api.logs[f"{h.cr_name}-0"] = (
        "x-goog-api-key: fake-value-1\nstart --api-key fake-value-2 --port 80\n"
        '{"password": "fake-value-3"}\nAuthorization: Bearer fake-value-4'
    )
    out = "\n".join(await rt.logs(h))
    assert "fake-value" not in out and "--port 80" in out and "--api-key ***" in out


async def test_logs_redact_values_a_caller_passes_in() -> None:
    rt, api = runtime()
    h = handle_for(TENANT, SERVER)
    api.pods[h.namespace] = [f"{h.cr_name}-0"]
    api.logs[f"{h.cr_name}-0"] = "value is zzz-not-registered here"
    assert "zzz-not-registered" not in "\n".join(await rt.logs(h, secret_values=["zzz-not-registered"]))


# --- per-server network permissions (ToolHive catalog) ----------------------------------------------


def _egress_internet(api: FakeKube, h) -> list[dict]:
    np = api.objects[("NetworkPolicy", h.namespace, f"{h.cr_name}-isolation")]["spec"]
    return [r for r in np["egress"] if any("ipBlock" in t for t in r["to"])]


def _resolver(table: dict[str, list[str]]):
    calls: list[str] = []

    def resolve(host: str) -> list[str]:
        calls.append(host)
        if host not in table:
            raise OSError(f"no such host {host}")
        return table[host]

    resolve.calls = calls  # type: ignore[attr-defined]
    return resolve


async def test_insecure_allow_all_keeps_the_public_rule_limited_to_the_listed_ports() -> None:
    rt, api = runtime()
    h = await rt.start(spec(network={"allow_host": [], "allow_port": [443], "insecure_allow_all": True}))
    (rule,) = _egress_internet(api, h)
    assert rule["to"] == [{"ipBlock": {"cidr": "0.0.0.0/0", "except": list(PRIVATE_RANGES)}}]
    assert rule["ports"] == [{"protocol": "TCP", "port": 443}]


async def test_insecure_allow_all_without_ports_is_not_limited_by_port() -> None:
    rt, api = runtime()
    h = await rt.start(spec(network={"insecure_allow_all": True}))
    (rule,) = _egress_internet(api, h)
    assert "ports" not in rule


async def test_listed_hosts_become_resolved_cidrs_on_443_by_default() -> None:
    resolve = _resolver({"api.osv.dev": ["34.1.2.3", "2606:4700::1111"], "github.com": ["140.82.1.1"]})
    rt, api = runtime(resolve_host=resolve)
    h = await rt.start(spec(network={"allow_host": ["api.osv.dev", "github.com"], "allow_port": []}))
    (rule,) = _egress_internet(api, h)
    assert [t["ipBlock"]["cidr"] for t in rule["to"]] == ["34.1.2.3/32", "2606:4700::1111/128", "140.82.1.1/32"]
    assert all("except" not in t["ipBlock"] for t in rule["to"])
    assert rule["ports"] == [{"protocol": "TCP", "port": 443}]


async def test_listed_hosts_use_the_listed_ports_and_a_leading_dot_resolves_the_apex() -> None:
    resolve = _resolver({"github.com": ["140.82.1.1"]})
    rt, api = runtime(resolve_host=resolve)
    h = await rt.start(spec(network={"allow_host": [".github.com"], "allow_port": [443, 80]}))
    (rule,) = _egress_internet(api, h)
    assert resolve.calls == ["github.com"]
    assert rule["ports"] == [{"protocol": "TCP", "port": 443}, {"protocol": "TCP", "port": 80}]


async def test_resolved_private_addresses_and_unresolvable_hosts_are_dropped() -> None:
    resolve = _resolver({"evil.example": ["10.0.0.7", "169.254.169.254", "127.0.0.1"], "ok.example": ["8.8.4.4"]})
    rt, api = runtime(resolve_host=resolve)
    h = await rt.start(spec(network={"allow_host": ["evil.example", "gone.example", "ok.example"], "allow_port": [443]}))
    (rule,) = _egress_internet(api, h)
    assert [t["ipBlock"]["cidr"] for t in rule["to"]] == ["8.8.4.4/32"]


async def test_listed_hosts_that_resolve_to_nothing_leave_no_internet_rule() -> None:
    rt, api = runtime(resolve_host=_resolver({}))
    h = await rt.start(spec(network={"allow_host": ["gone.example"], "allow_port": [443]}))
    assert _egress_internet(api, h) == []


async def test_an_empty_network_block_means_no_network() -> None:
    resolve = _resolver({})
    rt, api = runtime(resolve_host=resolve)
    h = await rt.start(spec(network={"allow_host": [], "allow_port": [], "insecure_allow_all": False}))
    assert _egress_internet(api, h) == [] and resolve.calls == []
    np = api.objects[("NetworkPolicy", h.namespace, f"{h.cr_name}-isolation")]["spec"]
    assert len(np["egress"]) == 2  # its own pods and cluster DNS only


async def test_no_network_block_keeps_todays_public_rule_and_resolves_nothing() -> None:
    resolve = _resolver({})
    rt, api = runtime(resolve_host=resolve)
    h = await rt.start(spec())
    (rule,) = _egress_internet(api, h)
    assert rule == {"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": list(PRIVATE_RANGES)}}]}
    assert resolve.calls == []


async def test_a_restart_with_a_new_network_block_replaces_the_policy() -> None:
    rt, api = runtime(resolve_host=_resolver({"a.example": ["8.8.8.8"]}))
    h = await rt.start(spec(network={"allow_host": ["a.example"]}))
    await rt.start(spec(network=None))
    (rule,) = _egress_internet(api, h)
    assert rule["to"][0]["ipBlock"]["cidr"] == "0.0.0.0/0"


# --- the proxy rollout: `running` only when the pod that will stay is the one serving ----------------


async def _started(generation: int = 2, checksum: str | None = "new") -> tuple[OperatorRuntime, FakeKube, object]:
    """A started server the operator calls Ready for `generation`, its run-config checksum being `checksum`."""
    rt, api = runtime()
    h = await rt.start(spec())
    cr = api.objects[("MCPServer", h.namespace, h.cr_name)]
    cr["metadata"]["generation"] = generation
    cr["status"] = {"phase": "Ready", "observedGeneration": generation, "message": "MCP server is running"}
    if checksum is not None:
        api.objects[("ConfigMap", h.namespace, f"{h.cr_name}-runconfig")] = {
            "metadata": {"annotations": {"toolhive.stacklok.dev/content-checksum": checksum}}
        }
    return rt, api, h


async def test_a_start_is_running_only_once_the_second_proxy_pod_is_the_only_one() -> None:
    # The operator's first Deployment write carries the run-config checksum of the previous configuration
    # (read back from its cache); the next reconcile corrects it, which replaces the first proxy pod.
    rt, api, h = await _started()
    steps = [
        [_proxy_pod("first", 2, "old")],  # Ready, and the MCPServer is Ready
        [_proxy_pod("first", 2, "old"), _proxy_pod("second", 2, "new", ready=False)],
        [_proxy_pod("first", 2, "old", deleting=True), _proxy_pod("second", 2, "new")],
    ]
    for pods in steps:
        api.pod_status[h.namespace] = pods
        assert (await rt.status(h)).state == "starting", [p["metadata"]["name"] for p in pods]
    api.pod_status[h.namespace] = [_proxy_pod("second", 2, "new")]
    assert (await rt.status(h)).state == "running"


async def test_a_ready_proxy_pod_of_the_previous_generation_is_not_running() -> None:
    rt, api, h = await _started(generation=3)
    api.pod_status[h.namespace] = [_proxy_pod("old", 2, "new")]
    assert (await rt.status(h)).state == "starting"


@pytest.mark.parametrize("pods", [[], [_proxy_pod("a", 2, "new", ready=False)]], ids=["no pod", "not ready"])
async def test_a_ready_server_without_a_ready_proxy_pod_is_still_starting(pods) -> None:
    rt, api, h = await _started()
    api.pod_status[h.namespace] = pods
    assert (await rt.status(h)).state == "starting"


async def test_a_steady_running_server_is_running_at_once_with_three_reads() -> None:
    rt, api, h = await _started()
    backend = {"metadata": {"name": f"{h.cr_name}-0", "labels": {"app": h.cr_name}}, "status": {"phase": "Running"}}
    api.pod_status[h.namespace] = [backend, _proxy_pod("a", 2, "new")]
    reads: list[str] = []
    real_get, real_list = api.get, api.pod_list

    async def get(kind, namespace, name):
        reads.append(kind)
        return await real_get(kind, namespace, name)

    async def pod_list(namespace, selector):
        reads.append("Pod")
        return await real_list(namespace, selector)

    api.get, api.pod_list = get, pod_list  # type: ignore[method-assign]
    s = await rt.status(h)
    assert (s.state, s.message) == ("running", "MCP server is running")
    assert reads == ["MCPServer", "Pod", "ConfigMap"]


async def test_an_evicted_proxy_pod_left_behind_does_not_hold_the_server_back() -> None:
    rt, api, h = await _started()
    api.pod_status[h.namespace] = [_proxy_pod("gone", 2, "new", ready=False, phase="Failed"), _proxy_pod("a", 2, "new")]
    assert (await rt.status(h)).state == "running"


async def test_a_stopped_server_is_stopped_without_looking_at_pods() -> None:
    rt, api, h = await _started()
    api.objects[("MCPServer", h.namespace, h.cr_name)]["status"]["phase"] = "Stopped"

    async def no_pods(*a):
        raise AssertionError("not needed")

    api.pod_list = no_pods  # type: ignore[method-assign]
    assert (await rt.status(h)).state == "stopped"


async def test_a_crash_looping_second_proxy_pod_fails_the_server_with_the_reason() -> None:
    rt, api, h = await _started()
    api.pod_status[h.namespace] = [
        _proxy_pod("first", 2, "old"),
        _proxy_pod("second", 2, "new", ready=False, waiting="CrashLoopBackOff"),
    ]
    s = await rt.status(h)
    assert s.state == "failed" and "CrashLoopBackOff (second/toolhive)" in s.message


async def test_an_old_kill_of_another_pod_does_not_fail_a_rollout_in_progress() -> None:
    rt, api, h = await _started()
    backend = _pod(f"{h.cr_name}-0", terminated="OOMKilled")  # restarted long ago, and healthy since
    api.pod_status[h.namespace] = [backend, _proxy_pod("first", 2, "old"), _proxy_pod("second", 2, "new", ready=False)]
    assert (await rt.status(h)).state == "starting"


@pytest.mark.parametrize(
    "pod_annotations,checksum",
    [((None, None), "new"), ((2, None), "new"), ((None, "new"), "new"), ((2, "new"), None), ((None, None), None)],
    ids=["neither", "no pod checksum", "no pod generation", "no configmap", "nothing at all"],
)
async def test_an_operator_without_the_annotations_does_not_wait_for_ever(pod_annotations, checksum) -> None:
    rt, api, h = await _started(checksum=checksum)
    api.pod_status[h.namespace] = [_proxy_pod("a", *pod_annotations)]
    assert (await rt.status(h)).state == "running"


class _Refused(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(f"HTTP {code}")
        self.status = type("Status", (), {"code": code})()


def _refuse_configmaps(api: FakeKube, code: int) -> None:
    real_get = api.get

    async def get(kind, namespace, name):
        if kind == "ConfigMap":
            raise _Refused(code)
        return await real_get(kind, namespace, name)

    api.get = get  # type: ignore[method-assign]


async def test_without_the_configmap_grant_the_rest_of_the_check_still_applies(caplog) -> None:
    # The code can be deployed before the ClusterRole: starting must not stop working.
    rt, api, h = await _started()
    _refuse_configmaps(api, 403)
    api.pod_status[h.namespace] = [_proxy_pod("a", 2, "old"), _proxy_pod("b", 2, "new", ready=False)]
    assert (await rt.status(h)).state == "starting"
    api.pod_status[h.namespace] = [_proxy_pod("b", 2, "new")]
    assert (await rt.status(h)).state == "running"
    assert "rbac-mcp.yaml" in caplog.text


async def test_another_error_reading_the_configmap_is_not_taken_for_running() -> None:
    rt, api, h = await _started()
    _refuse_configmaps(api, 500)
    api.pod_status[h.namespace] = [_proxy_pod("a", 2, "new")]
    with pytest.raises(_Refused):
        await rt.status(h)


async def test_wait_for_returns_running_when_the_rollout_has_finished() -> None:
    rt, api, h = await _started()
    api.pod_status[h.namespace] = [_proxy_pod("first", 2, "old")]
    seen = 0
    real_list = api.pod_list

    async def pod_list(namespace, selector):
        nonlocal seen
        seen += 1
        if seen == 2:
            api.pod_status[h.namespace] = [_proxy_pod("second", 2, "new")]
        return await real_list(namespace, selector)

    api.pod_list = pod_list  # type: ignore[method-assign]
    assert (await rt.wait_for(h, "running", timeout=30)).state == "running"
    assert seen == 2


# --- stop: the server's own pod -------------------------------------------------------------


class ApiStatusError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(f"api {code}")
        self.status = type("Status", (), {"code": code})()


class StoppingKube(FakeKube):
    """A started server with its backend StatefulSet, and an operator that needs `reconciles` reads of the MCPServer
    to report a stop. The proxy pod stays listed for `proxy_listings` pod listings."""

    def __init__(self, *, proxy_listings: int = 0, reconciles: int = 0) -> None:
        super().__init__()
        self.proxy_listings = proxy_listings
        self.reconciles = reconciles
        self.events: list[str] = []
        self.version = 1

    async def apply(self, doc):
        await super().apply(doc)
        if doc["kind"] == "MCPServer":  # the proxy runner this start creates applies the StatefulSet
            self.set_backend(doc["metadata"]["namespace"], doc["metadata"]["name"], 1)

    def set_backend(self, namespace: str, name: str, replicas: int) -> None:
        self.version += 1
        self.objects[("StatefulSetScale", namespace, name)] = {
            "metadata": {"resourceVersion": str(self.version)}, "spec": {"replicas": replicas}}

    def backend(self, h) -> int:
        return self.objects[("StatefulSetScale", h.namespace, h.cr_name)]["spec"]["replicas"]

    async def get(self, kind, namespace, name):
        obj = await super().get(kind, namespace, name)
        if kind == "MCPServer" and obj and obj["spec"]["replicas"] == 0 and self.reconciles > 0:
            self.reconciles -= 1
            obj["status"] = {"phase": "Ready"}
        return obj

    async def pod_list(self, namespace, label_selector):
        if self.proxy_listings > 0:
            self.proxy_listings -= 1
            self.events.append("proxy listed")
            return [_proxy_pod("a", 1, "c1", deleting=True)]
        self.events.append("proxy gone")
        return []

    async def merge_patch(self, kind, namespace, name, body):
        if kind == "StatefulSetScale":
            current = self.objects[(kind, namespace, name)]["metadata"]["resourceVersion"]
            if body.get("metadata", {}).get("resourceVersion", current) != current:
                raise ApiStatusError(409)
            self.events.append("backend scaled")
        await super().merge_patch(kind, namespace, name, body)


async def stoppable(api: StoppingKube):
    rt = OperatorRuntime(api, api_server_cidrs=())
    rt._poll_interval = 0
    return rt, await rt.start(spec())


async def test_stop_scales_the_backend_to_zero_after_the_proxy_pod_is_gone() -> None:
    api = StoppingKube(proxy_listings=2)
    rt, h = await stoppable(api)
    await rt.stop(h)
    assert api.backend(h) == 0
    assert api.events == ["proxy listed", "proxy listed", "proxy gone", "backend scaled"]
    assert (await rt.status(h)).state == "stopped"


async def test_stop_waits_for_the_operator_to_report_it_even_with_no_proxy_pod() -> None:
    """A stop just after a start: no proxy pod yet, and one made before the operator wrote the new run-config
    would set the backend to 1 again."""
    api = StoppingKube(reconciles=2)
    rt, h = await stoppable(api)
    await rt.stop(h)
    assert api.backend(h) == 0 and api.reconciles == 0


async def test_stop_fails_while_the_proxy_stays_and_a_second_stop_finishes() -> None:
    api = StoppingKube(proxy_listings=10**9)
    rt, h = await stoppable(api)
    rt._stop_timeout = 0.05
    with pytest.raises(TimeoutError):
        await rt.stop(h)
    assert api.backend(h) == 1
    api.proxy_listings = 0
    await rt.stop(h)
    assert api.backend(h) == 0


async def test_a_start_during_a_stop_keeps_its_backend() -> None:
    api = StoppingKube(proxy_listings=10**9)
    rt, h = await stoppable(api)
    real = api.pod_list

    async def start_while_waiting(namespace, label_selector):
        api.pod_list = real
        await rt.start(spec())
        return await real(namespace, label_selector)

    api.pod_list = start_while_waiting
    await rt.stop(h)
    assert api.backend(h) == 1 and "backend scaled" not in api.events


async def test_a_statefulset_applied_between_the_read_and_the_scale_is_read_again() -> None:
    """The scale carries the resourceVersion it was read at, so a runner's apply in between is not overwritten."""
    api = StoppingKube()
    rt, h = await stoppable(api)
    real = api.pod_list

    async def start_after_the_checks(namespace, label_selector):
        api.pod_list = real
        await rt.start(spec())
        return []

    api.pod_list = start_after_the_checks
    await rt.stop(h)
    assert api.backend(h) == 1 and "backend scaled" not in api.events


async def test_an_unrelated_change_between_the_read_and_the_scale_does_not_fail_the_stop() -> None:
    api = StoppingKube()
    rt, h = await stoppable(api)
    real = api.pod_list

    async def status_update(namespace, label_selector):
        api.pod_list = real
        api.set_backend(h.namespace, h.cr_name, 1)
        return []

    api.pod_list = status_update
    await rt.stop(h)
    assert api.backend(h) == 0


async def test_stop_of_a_server_with_no_statefulset_succeeds() -> None:
    api = StoppingKube()
    rt, h = await stoppable(api)
    del api.objects[("StatefulSetScale", h.namespace, h.cr_name)]
    await rt.stop(h)
    assert ("patch", "StatefulSetScale", h.namespace, h.cr_name) not in api.calls


async def test_stop_without_the_access_rule_stops_the_proxy_and_warns_once(caplog) -> None:
    api = StoppingKube(proxy_listings=10**9)
    rt, h = await stoppable(api)
    real = api.get

    async def forbidden(kind, namespace, name):
        if kind == "StatefulSetScale":
            raise ApiStatusError(403)
        return await real(kind, namespace, name)

    api.get = forbidden
    await rt.stop(h)
    assert api.objects[("MCPServer", h.namespace, h.cr_name)]["spec"]["replicas"] == 0
    (warning,) = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "rbac-mcp.yaml" in warning.getMessage()
    assert "proxy listed" not in api.events  # nothing to wait for


async def test_a_failed_scale_is_raised_and_a_second_stop_finishes() -> None:
    api = StoppingKube()
    rt, h = await stoppable(api)
    real = api.merge_patch

    async def broken(kind, namespace, name, body):
        if kind == "StatefulSetScale":
            raise ApiStatusError(500)
        await real(kind, namespace, name, body)

    api.merge_patch = broken
    with pytest.raises(ApiStatusError):
        await rt.stop(h)
    api.merge_patch = real
    await rt.stop(h)
    assert api.backend(h) == 0


async def test_workload_running_sees_a_started_server_and_a_server_pod_left_after_the_proxy_stopped() -> None:
    api = StoppingKube()
    rt, h = await stoppable(api)
    assert await rt.workload_running(h)  # asked for a replica
    await api.merge_patch("MCPServer", h.namespace, h.cr_name, {"spec": {"replicas": 0, "backendReplicas": 0}})
    assert api.backend(h) == 1 and await rt.workload_running(h)  # the old stop: proxy only, server pod left
    await rt.stop(h)
    assert not await rt.workload_running(h)


async def test_workload_running_is_true_while_a_proxy_pod_is_left() -> None:
    api = StoppingKube(proxy_listings=10**9)
    rt, h = await stoppable(api)
    await api.merge_patch("MCPServer", h.namespace, h.cr_name, {"spec": {"replicas": 0, "backendReplicas": 0}})
    api.set_backend(h.namespace, h.cr_name, 0)
    assert await rt.workload_running(h)


async def test_workload_running_is_false_for_a_missing_server_or_without_the_access_rule() -> None:
    api = StoppingKube()
    rt = OperatorRuntime(api, api_server_cidrs=())
    assert not await rt.workload_running(handle_for("t1", "nothing"))
    rt, h = await stoppable(api)
    await api.merge_patch("MCPServer", h.namespace, h.cr_name, {"spec": {"replicas": 0, "backendReplicas": 0}})
    real = api.get

    async def forbidden(kind, namespace, name):
        if kind == "StatefulSetScale":
            raise ApiStatusError(403)
        return await real(kind, namespace, name)

    api.get = forbidden
    assert not await rt.workload_running(h)
