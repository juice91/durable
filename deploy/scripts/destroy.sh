#!/usr/bin/env bash
# destroy.sh                      delete the Colima profile and with it every instance in the cluster
# destroy.sh --namespace NAME     delete only that instance (a second instance, deploy/k8s/README.md): its namespace, its MCP
#                                 tenant namespaces and its cluster-scoped names. Never touches the default instance,
#                                 the identity namespace `iam` or the Colima profile.
set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=deploy/scripts/lib.sh
source "${SCRIPT_DIR}/lib.sh"
if ! is_default_namespace; then
  require_command docker
  require_command kubectl
  guard_contexts
  printf 'Delete the namespace %s, its MCP tenant namespaces and its cluster roles, with all of their data? Type %s to continue: ' "$NAMESPACE" "$NAMESPACE"
  read -r confirmation
  if [[ "$confirmation" != "$NAMESPACE" ]]; then
    printf 'Cancelled.\n'
    exit 1
  fi
  tenant_namespaces=$(kubectl_for_profile get namespaces -o name | sed -n "s|^namespace/\(mcp-${NAMESPACE}-tenant-[0-9a-f]\{12\}\)\$|\1|p")
  for tenant_namespace in $tenant_namespaces; do
    kubectl_for_profile delete namespace "$tenant_namespace" --wait=false --ignore-not-found
  done
  kubectl_for_profile delete namespace "$NAMESPACE" --ignore-not-found
  kubectl_for_profile delete clusterrolebinding "${NAMESPACE}-mcp-tenant-admin" --ignore-not-found
  kubectl_for_profile delete clusterrole "${NAMESPACE}-mcp-tenant" "${NAMESPACE}-mcp-tenant-read" "${NAMESPACE}-mcp-tenant-admin" --ignore-not-found
  kubectl_for_profile delete validatingadmissionpolicybinding "${NAMESPACE}-mcp-tenant-names" --ignore-not-found
  kubectl_for_profile delete validatingadmissionpolicy "${NAMESPACE}-mcp-tenant-names" --ignore-not-found
  printf 'Deleted the instance %s. Files under its PYDANTICOS_BACKUP_DIR are not deleted.\n' "$NAMESPACE"
  exit 0
fi
require_command colima
printf 'Delete Colima profile %s and all of its Kubernetes data? Type %s to continue: ' "$PROFILE" "$PROFILE"
read -r confirmation
if [[ "$confirmation" != "$PROFILE" ]]; then
  printf 'Cancelled.\n'
  exit 1
fi
colima delete "$PROFILE"
printf 'Deleted Colima profile %s. Files under PYDANTICOS_DATA_DIR (default ~/pydanticos-data), including backups/, are not deleted.\n' "$PROFILE"
