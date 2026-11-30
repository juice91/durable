#!/usr/bin/env bash
# The worker versions of the running deployment.
#   workers.sh status   each worker StatefulSet, its application version and the workflows it still has to run
#   workers.sh retire   remove the older versions that have nothing left to run
set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=deploy/scripts/lib.sh
source "${SCRIPT_DIR}/lib.sh"
# shellcheck source=deploy/scripts/worker-sets.sh
source "${SCRIPT_DIR}/worker-sets.sh"

command_name=${1:-status}
[[ "$command_name" == status || "$command_name" == retire ]] || { printf 'Usage: %s [status|retire]\n' "$0" >&2; exit 64; }
require_command docker
require_command kubectl
guard_contexts

current=$(current_app_version)
sets=$(worker_sets)
for set_name in $sets; do
  version=$(version_of_set "$set_name")
  count=$(unfinished_workflows "$version")
  role=older
  [[ "$version" != "$current" ]] || role=current
  printf 'statefulset/%s: application version %s (%s), %s unfinished workflows\n' "$set_name" "$version" "$role" "$count"
  if [[ "$command_name" == status ]]; then
    if [[ "$role" == older ]] && ((count > 0)); then
      where=$(unfinished_where "$version")
      psql_dbos "SELECT workflow_uuid || '  ' || status || '  ' || name ${where} ORDER BY created_at LIMIT 50" | sed 's/^/  /'
    fi
  elif [[ "$role" == older ]] && ((count == 0)); then
    remove_worker_set "$set_name"
    printf 'Removed statefulset/%s.\n' "$set_name"
  fi
done
