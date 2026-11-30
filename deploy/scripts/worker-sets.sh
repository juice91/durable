#!/usr/bin/env bash
# The worker StatefulSets, one per DBOS application version. Sourced after
# lib.sh by up.sh, workers.sh and down.sh.
#
#   statefulset/worker           the version named by EAP_APP_VERSION in deploy/k8s/configmap.yaml (every first install)
#   statefulset/worker-<sha>     version v-<sha>, opened by the incompatible release of that commit
#   configmap/pydanticos-release EAP_CURRENT_APP_VERSION: the version new runs go to. A worker of another version only
#                                finishes its own runs.

release_config=pydanticos-release

base_app_version() {
  awk '$1 == "EAP_APP_VERSION:" {print $2; exit}' "${REPO_ROOT}/deploy/k8s/configmap.yaml"
}

# The StatefulSet of a version, and the version of a StatefulSet.
worker_set_of() { # VERSION
  if [[ "$1" == "$(base_app_version)" ]]; then printf 'worker\n'; else printf 'worker-%s\n' "${1#v-}"; fi
}
version_of_set() { # SET
  if [[ "$1" == worker ]]; then base_app_version; else printf 'v-%s\n' "${1#worker-}"; fi
}

# The version new runs go to now. A read error is a failure: guessing could replace the wrong workers.
current_app_version() {
  local version
  version=$(kubectl_for_profile -n "$NAMESPACE" get configmap "$release_config" --ignore-not-found \
    -o 'jsonpath={.data.EAP_CURRENT_APP_VERSION}') || return 1
  version=${version:-$(base_app_version)}
  [[ "$version" =~ ^v-[0-9a-f]{12}$ || "$version" == "$(base_app_version)" ]] || {
    printf 'The ConfigMap %s names an application version this script does not know: %s\n' "$release_config" "$version" >&2
    return 1
  }
  printf '%s\n' "$version"
}

set_release_version() { # VERSION
  kubectl_for_profile -n "$NAMESPACE" create configmap "$release_config" \
    --from-literal="EAP_CURRENT_APP_VERSION=$1" --dry-run=client -o yaml | kubectl_for_profile apply -f - >/dev/null
}

# The names of the worker StatefulSets in the cluster, one per line.
worker_sets() {
  local names
  names=$(kubectl_for_profile -n "$NAMESPACE" get statefulsets -o name) || return 1
  sed -n -E 's#^(statefulset(\.apps)?/)?(worker(-[0-9a-f]{12})?)$#\3#p' <<<"$names"
}

# Runs SQL in the DBOS system database. The SQL is a positional argument of the remote sh, so it needs no quoting.
psql_dbos() { # SQL
  # Single quotes are deliberate: the postgres container expands its own password.
  # shellcheck disable=SC2016
  kubectl_for_profile -n "$NAMESPACE" exec postgres-0 -- \
    sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d eap_dbos -v ON_ERROR_STOP=1 -tAc "$1"' sh "$1"
}

# What a version still has to run: queued, delayed and pending workflows, the sleeping and approval-waiting included.
unfinished_where() { # VERSION
  [[ "$1" =~ ^[A-Za-z0-9._-]+$ ]] || return 1
  printf "FROM dbos.workflow_status WHERE application_version = '%s' AND status IN ('PENDING','ENQUEUED','DELAYED')" "$1"
}

# Prints the count; 0 before DBOS has made its tables. Fails when it cannot be read: unknown is not none.
unfinished_workflows() { # VERSION
  local output where
  where=$(unfinished_where "$1") || return 1
  if output=$(psql_dbos "SELECT count(*) ${where}" 2>&1); then
    output=$(grep -E '^[0-9]+$' <<<"$output" | tail -n1)
    [[ -n "$output" ]] || { printf 'Could not read the unfinished workflows of version %s.\n' "$1" >&2; return 1; }
    printf '%s\n' "$output"
  elif grep -q 'workflow_status" does not exist' <<<"$output"; then
    printf '0\n'
  else
    printf '%s\n' "$output" >&2
    return 1
  fi
}

# Removes the StatefulSet of a version that has nothing left to run.
remove_worker_set() { # SET
  kubectl_for_profile -n "$NAMESPACE" delete statefulset "$1" --ignore-not-found --wait=true --timeout=3m >/dev/null
}
