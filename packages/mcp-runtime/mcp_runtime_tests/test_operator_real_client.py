"""`OperatorRuntime` over the real `LightkubeApi` and lightkube client. Only the HTTP transport is faked, and it
answers with JSON as the API server sends it: lightkube turns built-in kinds into model objects, not dicts."""

from __future__ import annotations

import json
import logging

import httpx2 as httpx  # lightkube's HTTP library
import pytest
from eap_mcp_runtime import OperatorRuntime, handle_for
from eap_mcp_runtime import k8s_models as m
from eap_mcp_runtime.operator import LightkubeApi
from lightkube import ApiError, AsyncClient
from lightkube.config.kubeconfig import KubeConfig
from lightkube.config.models import Cluster, User

from mcp_runtime_tests.test_operator_unit import SERVER, TENANT, spec

pytestmark = pytest.mark.anyio

GENERATION = 3
HANDLE = handle_for(TENANT, SERVER)
PLURALS = {
    "Namespace": "namespaces", "RoleBinding": "rolebindings", "NetworkPolicy": "networkpolicies",
    "LimitRange": "limitranges", "ResourceQuota": "resourcequotas", "Secret": "secrets",
    "MCPServer": "mcpservers", "ConfigMap": "configmaps",
}


class ApiServer:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict] = {}  # (plural, name)
        self.pods: list[dict] = []
        self.page_size = 500
        self.errors: dict[str, int] = {}  # plural -> status
        self.requests: list[tuple[str, str]] = []
        self.sent: list[dict] = []
        self.log = ""
        self.conflicts = 0  # scale patches to refuse as if the StatefulSet had just changed

    def put(self, plural: str, name: str, obj: dict) -> None:
        self.objects[(plural, name)] = obj

    def server(self, phase: str = "Ready", checksum: str | None = "new") -> None:
        """A started MCPServer the operator has seen, and its run-config."""
        self.put("mcpservers", HANDLE.cr_name, {
            "apiVersion": m.API_VERSION, "kind": m.KIND,
            "metadata": {"name": HANDLE.cr_name, "namespace": HANDLE.namespace, "generation": GENERATION},
            "spec": {"replicas": 1}, "status": {"phase": phase, "observedGeneration": GENERATION},
        })
        if checksum:
            self.put("configmaps", m.runconfig_name(HANDLE.cr_name), {
                "apiVersion": "v1", "kind": "ConfigMap",
                "metadata": {"name": "c", "annotations": {m.CONTENT_CHECKSUM_ANNOTATION: checksum}},
            })

    def backend(self, replicas: int) -> None:
        """The server's StatefulSet, seen through its scale subresource."""
        spec = {"replicas": replicas} if replicas else {}  # the API server omits a zero
        self.put("statefulsets/scale", HANDLE.cr_name, {
            "apiVersion": "autoscaling/v1", "kind": "Scale",
            "metadata": {"name": HANDLE.cr_name, "namespace": HANDLE.namespace, "resourceVersion": "7"},
            "spec": spec, "status": {"replicas": replicas},
        })

    async def send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        self.requests.append((request.method, request.url.path))

        def reply(code: int, body: dict) -> httpx.Response:
            return httpx.Response(code, json=body, request=request)

        def failure(code: int) -> httpx.Response:
            return reply(code, {"apiVersion": "v1", "kind": "Status", "code": code, "status": "Failure"})

        if parts[-1] == "log":
            return httpx.Response(200, text=self.log, request=request)
        if parts[-1] == "pods":
            if "pods" in self.errors:
                return failure(self.errors["pods"])
            start = int(request.url.params.get("continue", "0"))
            page = self.pods[start:start + self.page_size]
            more = start + self.page_size < len(self.pods)
            metadata = {"resourceVersion": "1", **({"continue": str(start + self.page_size)} if more else {})}
            return reply(200, {"apiVersion": "v1", "kind": "PodList", "metadata": metadata, "items": page})
        plural, name = parts[-2], parts[-1]
        if name == "scale":
            plural, name = f"{parts[-3]}/scale", parts[-2]
        if plural in self.errors:
            return failure(self.errors[plural])
        if request.method == "PATCH":
            body = json.loads(request.content)
            self.sent.append(body)
            if plural == "statefulsets/scale" and self.conflicts:
                self.conflicts -= 1
                return failure(409)
            if "apply-patch" in request.headers["content-type"]:
                self.objects[(plural, name)] = body
            else:
                for section, values in body.items():
                    self.objects[(plural, name)].setdefault(section, {}).update(values)
                if plural == "mcpservers" and body.get("spec", {}).get("replicas") == 0:  # the operator
                    self.objects[(plural, name)]["status"] = {"phase": "Stopped", "observedGeneration": GENERATION}
            return reply(200, self.objects[(plural, name)])
        if (plural, name) not in self.objects:
            return failure(404)
        if request.method == "DELETE":
            del self.objects[(plural, name)]
            return reply(200, {"apiVersion": "v1", "kind": "Status", "status": "Success"})
        return reply(200, self.objects[(plural, name)])


def runtime() -> tuple[OperatorRuntime, ApiServer]:
    api = ApiServer()
    client = AsyncClient(config=KubeConfig.from_one(cluster=Cluster(server="http://example.com"), user=User()),
                         field_manager="test")
    client._client._client.send = api.send  # type: ignore[attr-defined]
    rt = OperatorRuntime(LightkubeApi(client), api_server_cidrs=("192.0.2.1/32",))
    rt._poll_interval = 0
    return rt, api


def proxy(name: str = "p", *, checksum: str = "new", generation: int = GENERATION, ready: bool = True,
          deleting: bool = False, **container) -> dict:
    return pod(name, {"app": "mcpserver", "toolhive-name": HANDLE.cr_name}, checksum=checksum,
               generation=generation, ready=ready, deleting=deleting, **container)


def backend(*, generation: int = GENERATION, ready: bool = True, deleting: bool = False, **container) -> dict:
    return pod(f"{HANDLE.cr_name}-0", {"app": HANDLE.cr_name, "toolhive-name": HANDLE.cr_name},
               generation=generation, ready=ready, deleting=deleting, **container)


def pod(name, labels, *, generation, ready, deleting, checksum=None, state=None, last=None, phase="Running") -> dict:
    annotations = {m.GENERATION_ANNOTATION: str(generation)}
    if checksum:
        annotations[m.CHECKSUM_ANNOTATION] = checksum
    metadata = {"name": name, "labels": labels, "annotations": annotations}
    if deleting:
        metadata["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    status = {"name": "mcp", "ready": ready, "restartCount": 1, "image": "i", "imageID": "",
              "state": state or {"running": {"startedAt": "2026-01-01T00:00:00Z"}}}
    if last:
        status["lastState"] = {"terminated": {"exitCode": 137, "reason": last, "finishedAt": "2026-01-01T00:00:00Z"}}
    return {"metadata": metadata, "status": {
        "phase": phase, "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        "containerStatuses": [status]}}


CRASHING = {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off"}}


async def state_of(rt: OperatorRuntime) -> str:
    return (await rt.status(HANDLE)).state


async def test_start_sends_every_document_as_built() -> None:
    rt, api = runtime()
    built: list[dict] = []
    real = rt._api.apply

    async def record(doc: dict) -> None:
        built.append(doc)
        await real(doc)

    rt._api.apply = record  # type: ignore[method-assign]
    assert await rt.start(spec()) == HANDLE
    assert api.sent == built
    assert {d["kind"] for d in built} == set(PLURALS) - {"ConfigMap"}


async def test_a_steady_ready_server_is_running() -> None:
    rt, api = runtime()
    api.server()
    api.pods = [proxy(), backend()]
    assert await state_of(rt) == "running"


async def test_the_two_replicaset_start_is_running_only_when_the_second_proxy_is_alone() -> None:
    rt, api = runtime()
    api.server()
    seen = []
    for pods in ([proxy("a", checksum="old")],
                 [proxy("a", checksum="old"), proxy("b", ready=False)],
                 [proxy("a", checksum="old", deleting=True), proxy("b")],
                 [proxy("b")]):
        api.pods = pods
        seen.append(await state_of(rt))
    assert seen == ["starting", "starting", "starting", "running"]


async def test_a_terminating_proxy_pod_is_not_running() -> None:
    rt, api = runtime()
    api.server()
    api.pods = [proxy(deleting=True)]
    assert await state_of(rt) == "starting"


async def test_an_empty_and_a_paginated_pod_list() -> None:
    rt, api = runtime()
    api.server()
    assert await state_of(rt) == "starting"
    api.page_size = 1
    api.pods = [backend(), proxy("a"), proxy("b")]
    assert await state_of(rt) == "starting"  # the second page is read: two proxy pods
    api.pods = [backend(), proxy("a")]
    assert await state_of(rt) == "running"


@pytest.mark.parametrize("phase,pods", [
    ("Pending", [backend(ready=False, state=CRASHING)]),
    ("Pending", [backend(ready=False, last="OOMKilled")]),
    ("Ready", [proxy(ready=False, state=CRASHING)]),
])
async def test_a_crash_looping_pod_of_this_start_is_failed(phase, pods) -> None:
    rt, api = runtime()
    api.server(phase)
    api.pods = pods
    status = await rt.status(HANDLE)
    assert status.state == "failed" and ("CrashLoopBackOff" in status.message or "OOMKilled" in status.message)


@pytest.mark.parametrize("leftover", [
    backend(last="OOMKilled"),  # recovered: its container is ready
    backend(generation=GENERATION - 2, ready=False, state=CRASHING),  # from before this start, about to be replaced
    backend(ready=False, deleting=True, state=CRASHING),
    backend(ready=False, phase="Failed", last="OOMKilled"),  # evicted: stays listed
], ids=["recovered", "previous generation", "terminating", "evicted"])
async def test_an_earlier_failure_does_not_fail_a_start(leftover) -> None:
    rt, api = runtime()
    api.server("Pending")
    api.pods = [leftover]
    assert await state_of(rt) == "starting"


async def test_an_unreadable_pod_list_is_logged_while_pending(caplog) -> None:
    rt, api = runtime()
    api.server("Pending")
    api.errors["pods"] = 500
    with caplog.at_level(logging.WARNING):
        assert await state_of(rt) == "starting"
    (record,) = caplog.records
    assert "ApiError" in record.getMessage()


async def test_a_forbidden_run_config_is_tolerated_and_logged(caplog) -> None:
    rt, api = runtime()
    api.server()
    api.pods = [proxy()]
    api.errors["configmaps"] = 403
    assert await state_of(rt) == "running"
    assert "rbac-mcp.yaml" in caplog.text


async def test_a_missing_run_config_is_not_held_against_the_pod() -> None:
    rt, api = runtime()
    api.server(checksum=None)
    api.pods = [proxy()]
    assert await state_of(rt) == "running"


async def test_another_run_config_error_is_raised() -> None:
    rt, api = runtime()
    api.server()
    api.pods = [proxy()]
    api.errors["configmaps"] = 500
    with pytest.raises(ApiError):
        await rt.status(HANDLE)


def scale_patches(api: ApiServer) -> list[str]:
    return [path for verb, path in api.requests if verb == "PATCH" and path.endswith("/scale")]


async def test_stop_scales_the_proxy_and_then_the_servers_statefulset_to_zero() -> None:
    rt, api = runtime()
    api.server()
    api.backend(1)
    await rt.stop(HANDLE)
    assert api.objects[("mcpservers", HANDLE.cr_name)]["spec"] == {"replicas": 0, "backendReplicas": 0}
    assert scale_patches(api) == [f"/apis/apps/v1/namespaces/{HANDLE.namespace}/statefulsets/{HANDLE.cr_name}/scale"]
    assert api.sent[-1] == {"metadata": {"resourceVersion": "7"}, "spec": {"replicas": 0}}
    del api.objects[("mcpservers", HANDLE.cr_name)]
    await rt.stop(HANDLE)  # 404: nothing to stop
    assert (await rt.status(HANDLE)).state == "absent"


@pytest.mark.parametrize("replicas", [0, None], ids=["at zero", "no StatefulSet"])
async def test_stop_leaves_a_backend_that_has_nothing_to_scale(replicas) -> None:
    rt, api = runtime()
    api.server()
    if replicas is not None:
        api.backend(replicas)
    await rt.stop(HANDLE)
    assert not scale_patches(api)


async def test_stop_reads_the_scale_again_after_a_conflict() -> None:
    rt, api = runtime()
    api.server()
    api.backend(1)
    api.conflicts = 1
    await rt.stop(HANDLE)
    assert len(scale_patches(api)) == 2
    assert api.objects[("statefulsets/scale", HANDLE.cr_name)]["spec"] == {"replicas": 0}


async def test_stop_that_may_not_read_the_scale_still_stops_the_proxy(caplog) -> None:
    rt, api = runtime()
    api.server()
    api.errors["statefulsets/scale"] = 403
    await rt.stop(HANDLE)
    assert api.objects[("mcpservers", HANDLE.cr_name)]["spec"]["replicas"] == 0
    assert "rbac-mcp.yaml" in caplog.text and not scale_patches(api)


async def test_delete_waits_for_the_pods_and_ignores_what_is_missing() -> None:
    rt, api = runtime()
    api.server()
    api.pods = [backend()]
    real = api.send
    listings = 0

    async def pods_go_after_two_listings(request: httpx.Request, **kwargs) -> httpx.Response:
        nonlocal listings
        if request.url.path.endswith("/pods"):
            listings += 1
            if listings > 2:
                api.pods = []
        return await real(request, **kwargs)

    rt._api._client._client._client.send = pods_go_after_two_listings  # type: ignore[attr-defined]
    await rt.delete(HANDLE)
    assert listings == 3 and ("mcpservers", HANDLE.cr_name) not in api.objects
    assert [p for verb, p in api.requests if verb == "DELETE" and "/networkpolicies/" in p]


async def test_logs_returns_the_pods_lines_redacted() -> None:
    rt, api = runtime()
    api.pods = [backend()]
    api.log = "first\nvalue fake-value\nlast\n"
    assert await rt.logs(HANDLE, secret_values=("fake-value",)) == ["first", "value ***", "last"]
