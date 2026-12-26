"""Kubernetes documents for a managed MCP server, verified against the live ToolHive 0.65.0 CRD.

Verified facts (`kubectl get crd mcpservers.toolhive.stacklok.dev`, operator 0.65.0):

* Group `toolhive.stacklok.dev`. `v1beta1` is the storage version; `v1alpha1` is served but
  deprecated. We use `v1beta1`.
* Secret references: `spec.secrets[]` of `{name, key, targetEnvName}` (`name` and `key` required;
  `targetEnvName` defaults to `key`). `name` is a Kubernetes Secret in the CR's namespace. The
  operator injects it as `secretKeyRef` env on the MCP container. `spec.env[]` is `{name, value}`
  with both required, so it is only ever used for non-secret values.
* `spec.replicas` is the proxy runner Deployment, `spec.backendReplicas` the MCP server
  StatefulSet. Both 0 gives `status.phase: Stopped` ("scaled to zero").
* `status.phase` is one of Pending, Ready, Failed, Terminating, Stopped. `status.url` is
  `http://mcp-<cr>-proxy.<ns>.svc.cluster.local:8080/mcp`.
* Operator-created objects: Service `mcp-<cr>-proxy` (proxy port), Deployment `<cr>` (proxy),
  StatefulSet `<cr>` (backend, pod `<cr>-0`). Every pod carries `toolhive-name=<cr>`.
* The proxy and backend pods are told apart by labels: the proxy runner pod has `app=mcpserver`
  (and `app.kubernetes.io/name=mcpserver`), the backend pod `app=<cr>` plus `toolhive-basename`,
  `toolhive-port` and `toolhive-transport`; both have `toolhive-name=<cr>`. Only the proxy talks to
  the API server (`attach`), and only it has a service account token; the backend has none.
* `spec.resources` only reaches the proxy Deployment; limits for the MCP container go through
  `spec.podTemplateSpec.spec.containers[name=mcp]` (MR.0 spike).
* Proxy pod template annotations: `toolhive.stacklok.dev/mcpserver-generation` (the MCPServer's
  `metadata.generation`) and `toolhive.stacklok.dev/runconfig-checksum` (the
  `toolhive.stacklok.dev/content-checksum` annotation of ConfigMap `<cr>-runconfig`). The controller writes
  the status, then the ConfigMap, then the Deployment, and reads the checksum through its cache (v0.65.0 source),
  so the first Deployment write after a change can carry the old one. `Ready` means any one proxy pod is ready.
* Only the proxy runner applies the backend StatefulSet, once when it starts (server-side apply, forced, with
  `replicas` = `spec.backendReplicas`); the operator only adopts it. So `backendReplicas: 0`, set together with
  `replicas: 0`, never reaches it, and `stop()` scales it through `statefulsets/scale` (v0.65.0 source).
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from typing import Any

GROUP = "toolhive.stacklok.dev"
VERSION = "v1beta1"
API_VERSION = f"{GROUP}/{VERSION}"
KIND = "MCPServer"
PLURAL = "mcpservers"

SECRETS_FIELD = "secrets"  # spec.secrets[] = {name, key, targetEnvName}
PHASES = ("Pending", "Ready", "Failed", "Terminating", "Stopped")
MCP_CONTAINER = "mcp"
PROXY_PORT = 8080
POD_LABEL = "toolhive-name"
GENERATION_ANNOTATION = "toolhive.stacklok.dev/mcpserver-generation"  # on the proxy pod
CHECKSUM_ANNOTATION = "toolhive.stacklok.dev/runconfig-checksum"  # on the proxy pod
CONTENT_CHECKSUM_ANNOTATION = "toolhive.stacklok.dev/content-checksum"  # on the run-config ConfigMap

MANAGED_BY = {"app.kubernetes.io/managed-by": "pydanticos-mcp-runtime"}


# The namespace the platform pods run in. It names one platform instance: with the default, every name below is what the
# first instance has always used; another value (a second instance in the same cluster, deploy/k8s/README.md) gets its own
# cluster role names and tenant namespaces, so two instances with the same tenant id do not share anything.
PLATFORM_NAMESPACE_ENV = "EAP_MCP_PLATFORM_NAMESPACE"
DEFAULT_PLATFORM_NAMESPACE = "pydanticos"
_DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
# `mcp-<namespace>-tenant-<12 hex>` must stay a namespace name (63 characters at most).
MAX_PLATFORM_NAMESPACE = 30


def platform_namespace(value: str | None = None) -> str:
    """The platform namespace: `value`, else EAP_MCP_PLATFORM_NAMESPACE, else `pydanticos`. Refuses what is not a
    short DNS label, because the name goes into namespace and ClusterRole names."""
    name = (value if value is not None else os.environ.get(PLATFORM_NAMESPACE_ENV, "")).strip() or DEFAULT_PLATFORM_NAMESPACE
    if len(name) > MAX_PLATFORM_NAMESPACE or not _DNS_LABEL.fullmatch(name):
        raise ValueError(f"{PLATFORM_NAMESPACE_ENV} must be a DNS label of at most {MAX_PLATFORM_NAMESPACE} characters")
    return name


def tenant_role_name(platform_ns: str | None = None, *, read: bool = False) -> str:
    """The ClusterRole bound inside a tenant namespace (deploy/k8s/rbac-mcp.yaml): cluster scoped, so it carries the
    instance name. `pydanticos-mcp-tenant[-read]` for the default instance."""
    return f"{platform_namespace(platform_ns)}-mcp-tenant" + ("-read" if read else "")


def namespace_prefix(platform_ns: str | None = None) -> str:
    """`mcp-tenant-` for the default instance (existing tenant namespaces stay valid), `mcp-<namespace>-tenant-` else."""
    ns = platform_namespace(platform_ns)
    return "mcp-tenant-" if ns == DEFAULT_PLATFORM_NAMESPACE else f"mcp-{ns}-tenant-"


def namespace_name(tenant_id: str | uuid.UUID, platform_ns: str | None = None) -> str:
    return namespace_prefix(platform_ns) + hashlib.sha256(str(tenant_id).encode()).hexdigest()[:12]


def cr_name(server_id: str | uuid.UUID) -> str:
    return "s-" + str(server_id).replace("-", "").lower()[:12]


def secret_name(cr: str) -> str:
    return f"{cr}-env"


def runconfig_name(cr: str) -> str:
    """The operator's run-config ConfigMap for a CR."""
    return f"{cr}-runconfig"


def proxy_service_name(cr: str) -> str:
    """The operator's proxy Service for a CR (verified: `mcp-<cr>-proxy`)."""
    return f"mcp-{cr}-proxy"


def endpoint_url(namespace: str, cr: str, port: int = PROXY_PORT) -> str:
    return f"http://{proxy_service_name(cr)}.{namespace}.svc:{port}/mcp"


def lightkube_mcpserver() -> Any:
    """The lightkube generic resource class for MCPServer (imported lazily)."""
    from lightkube.generic_resource import create_namespaced_resource

    return create_namespaced_resource(GROUP, VERSION, KIND, PLURAL)
