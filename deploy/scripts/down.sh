#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=deploy/scripts/lib.sh
source "${SCRIPT_DIR}/lib.sh"
# shellcheck source=deploy/scripts/worker-sets.sh
source "${SCRIPT_DIR}/worker-sets.sh"
require_command docker
require_command kubectl
guard_contexts
# Every application version's workers (worker-sets.sh).
workers=()
for set_name in $(worker_sets); do workers+=("statefulset/$set_name"); done
((${#workers[@]})) || workers=(statefulset/worker)
kubectl_for_profile -n "$NAMESPACE" scale "${workers[@]}" deployment/api deployment/studio --replicas=0
printf 'Application workloads are scaled to zero; Postgres, LGTM, PVCs, and backups remain.\n'
