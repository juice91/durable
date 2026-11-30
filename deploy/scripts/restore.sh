#!/usr/bin/env bash
# Restore the databases, then quiesce the platform.
#
#   restore.sh --cluster ARCHIVE|latest            the whole cluster at one point, from a physical backup
#   restore.sh --app DUMP|latest --dbos DUMP|latest    eap_app and eap_dbos from two logical dumps
#   restore.sh quiesce                             run the quiesce again (it failed, or the data was restored by hand)
#   restore.sh status                              whether the platform is quiesced, and the report
#   restore.sh release [--keep-schedules-paused]   end the quiesce and start the workers
#
# A restore always ends quiesced: nothing that was under way at the backup point goes on by itself. The ConfigMap
# restore-in-progress is set before anything is touched; while it exists up.sh refuses to deploy, and it goes only with
# the release. No worker is started before the quiesce succeeded, and only the release starts one.
# Asks for confirmation. Does not delete or rewrite the backup files.
# Reads the database password from the postgres container environment.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=deploy/scripts/lib.sh
source "${SCRIPT_DIR}/lib.sh"
# shellcheck source=deploy/scripts/worker-sets.sh
source "${SCRIPT_DIR}/worker-sets.sh"

restore_marker=restore-in-progress
backup_marker=deploy-in-progress
poll=${PYDANTICOS_RESTORE_POLL:-3}
wait_timeout=${PYDANTICOS_RESTORE_TIMEOUT:-900}

usage() {
  printf 'Usage: %s --cluster ARCHIVE|latest\n       %s --app APP_DUMP|latest --dbos DBOS_DUMP|latest\n       %s quiesce | status | release [--keep-schedules-paused]\n' \
    "$0" "$0" "$0" >&2
}

backup_directory() {
  if [[ -n "${PYDANTICOS_BACKUP_DIR:-}" ]]; then
    printf '%s\n' "$PYDANTICOS_BACKUP_DIR"
    return
  fi
  local data=${PYDANTICOS_DATA_DIR:-${HOME}/pydanticos-data}
  printf '%s\n' "${data%/}/backups"
}

# ---- The backup files -------------------------------------------------------------------------------------------------

# Missing, partial, and empty files are not backups. No cluster calls.
validate_dump_shape() {
  local dump=$1
  if [[ ! -f "$dump" ]]; then
    printf 'Dump file is missing: %s\n' "$dump" >&2
    return 1
  fi
  if [[ "$dump" == *.partial ]]; then
    printf 'Refusing a partial dump: %s\n' "$dump" >&2
    return 1
  fi
  if [[ ! -s "$dump" ]]; then
    printf 'Refusing an empty dump: %s\n' "$dump" >&2
    return 1
  fi
}

# pg_restore --list reads the archive from stdin. Custom format is seekable
# enough on this image; the previous local proof listed a dump this way.
list_dump() {
  local dump=$1
  if ! kubectl_for_profile -n "$NAMESPACE" exec -i postgres-0 -- pg_restore --list <"$dump" >/dev/null; then
    printf 'Refusing a dump pg_restore cannot list: %s\n' "$dump" >&2
    return 1
  fi
}

# Newest valid eap_app-*.dump or eap_dbos-*.dump. Skips empty files, partial
# files, and archives pg_restore cannot list.
pick_latest() {
  local db=$1 dir=$2
  local -a candidates=()
  local file chosen="" i
  if [[ ! -d "$dir" ]]; then
    printf 'Backup directory is missing: %s\n' "$dir" >&2
    return 1
  fi
  shopt -s nullglob
  candidates=("$dir"/"$db"-*.dump)
  shopt -u nullglob
  if ((${#candidates[@]} == 0)); then
    printf 'No valid %s dump in %s. Empty files, partial files, and dumps pg_restore cannot list were skipped.\n' "$db" "$dir" >&2
    return 1
  fi
  for ((i=${#candidates[@]} - 1; i >= 0; i--)); do
    file=${candidates[$i]}
    if [[ "$file" == *.partial ]]; then
      printf 'Skipping partial dump: %s\n' "$file" >&2
      continue
    fi
    if [[ ! -s "$file" ]]; then
      printf 'Skipping empty dump: %s\n' "$file" >&2
      continue
    fi
    if ! kubectl_for_profile -n "$NAMESPACE" exec -i postgres-0 -- pg_restore --list <"$file" >/dev/null 2>&1; then
      printf 'Skipping dump pg_restore cannot list: %s\n' "$file" >&2
      continue
    fi
    chosen=$file
    break
  done
  if [[ -z "$chosen" ]]; then
    printf 'No valid %s dump in %s. Empty files, partial files, and dumps pg_restore cannot list were skipped.\n' "$db" "$dir" >&2
    return 1
  fi
  printf '%s\n' "$chosen"
}

resolve_dump() {
  local db=$1 value=$2
  if [[ "$value" == latest ]]; then
    pick_latest "$db" "$(backup_directory)" || return 1
    return 0
  fi
  validate_dump_shape "$value" || return 1
  printf '%s\n' "$value"
}

# A cluster archive holds the data, the WAL that makes it consistent, and the manifest both are checked against.
complete_cluster_archive() {
  local members member
  [[ -f "$1" && -s "$1" && "$1" != *.partial ]] || return 1
  members=$(tar -tf "$1" 2>/dev/null) || return 1
  for member in base.tar.gz pg_wal.tar.gz backup_manifest; do
    grep -qx "$member" <<<"$members" || return 1
  done
}

resolve_cluster() {
  local value=$1 dir i
  local -a candidates=()
  if [[ "$value" != latest ]]; then
    complete_cluster_archive "$value" || {
      printf 'Refusing a missing or incomplete cluster backup: %s\n' "$value" >&2
      return 1
    }
    printf '%s\n' "$value"
    return 0
  fi
  dir=$(backup_directory)
  shopt -s nullglob
  candidates=("$dir"/cluster-*.tar)
  shopt -u nullglob
  for ((i=${#candidates[@]} - 1; i >= 0; i--)); do
    if complete_cluster_archive "${candidates[$i]}"; then
      printf '%s\n' "${candidates[$i]}"
      return 0
    fi
    printf 'Skipping incomplete cluster backup: %s\n' "${candidates[$i]}" >&2
  done
  printf 'No complete cluster backup (cluster-*.tar) in %s.\n' "$dir" >&2
  return 1
}

# ---- The cluster ------------------------------------------------------------------------------------------------------

kube() { kubectl_for_profile -n "$NAMESPACE" "$@"; }

replicas_of() { # NAMESPACE KIND/NAME ; empty when it does not exist
  kubectl_for_profile -n "$1" get "$2" --ignore-not-found -o 'jsonpath={.spec.replicas}'
}

quiesce_image() {
  local image
  image=$(kube get deployment api --ignore-not-found -o 'jsonpath={.spec.template.spec.containers[0].image}') || return 1
  [[ "$image" =~ ^[A-Za-z0-9._/:@-]+$ ]] || {
    printf 'The API deployment names no image to run the quiesce with. Deploy the platform first (deploy/scripts/up.sh), then restore.\n' >&2
    return 1
  }
  printf '%s\n' "$image"
}

refuse_during_a_backup() {
  local pods running
  pods=$(kube get pods -l app.kubernetes.io/name=postgres-backup \
    -o 'jsonpath={range .items[*]}{.metadata.name} {.status.phase}{"\n"}{end}')
  running=$(awk '$1 != "" && $2 != "Succeeded" && $2 != "Failed" {printf "%s%s", sep, $1; sep=" "}' <<<"$pods")
  [[ -z "$running" ]] || {
    printf 'A postgres-backup job is running (pods: %s). Wait for it, or delete its Job, then run this again. Nothing was changed.\n' "$running" >&2
    return 1
  }
}

wait_until_gone() { # DESCRIPTION KUBECTL_ARGS...
  local what=$1 started=$SECONDS found
  shift
  while true; do
    found=$(kube "$@") || return 1
    [[ -n "$found" ]] || return 0
    ((SECONDS - started < wait_timeout)) || {
      printf 'Timed out after %s seconds waiting for %s to stop.\n' "$wait_timeout" "$what" >&2
      return 1
    }
    sleep "$poll"
  done
}

# The ConfigMap records what ran before ("namespace:kind/name=replicas ..."), once: a repeated restore finds everything
# at 0 and must not forget.
mark_restore() {
  local existing workloads="" target replicas set_name
  existing=$(kube get configmap "$restore_marker" --ignore-not-found -o name)
  if [[ -z "$existing" ]]; then
    local targets=("$NAMESPACE:deployment/api" "$NAMESPACE:deployment/studio" iam:deployment/zitadel iam:deployment/openfga)
    local sets
    sets=$(worker_sets) || return 1
    for set_name in $sets; do targets+=("$NAMESPACE:statefulset/$set_name"); done
    for target in "${targets[@]}"; do
      replicas=$(replicas_of "${target%%:*}" "${target#*:}") || return 1
      [[ -z "$replicas" ]] || workloads+="${target}=${replicas} "
    done
    kube create configmap "$restore_marker" --from-literal="workloads=${workloads% }" >/dev/null
  fi
  # No backup runs against a database that is being replaced (backup-job.sh waits for this ConfigMap).
  kube delete configmap "$backup_marker" --ignore-not-found >/dev/null
  kube create configmap "$backup_marker" --from-literal="expires-at=$(($(date +%s) + 21600))" >/dev/null
}

recorded_workloads() {
  kube get configmap "$restore_marker" --ignore-not-found -o 'jsonpath={.data.workloads}'
}

recorded_replicas() { # NAMESPACE:KIND/NAME
  local entry
  for entry in $(recorded_workloads); do
    if [[ "${entry%=*}" == "$1" ]]; then
      printf '%s\n' "${entry##*=}"
      return 0
    fi
  done
  printf '0\n'
}

# Every writer of the databases stops: the workers of every version, then the API.
stop_writers() {
  local sets set_name
  sets=$(worker_sets) || return 1
  for set_name in $sets; do kube scale "statefulset/$set_name" --replicas=0; done
  wait_until_gone 'the worker pods' get pods -l app.kubernetes.io/name=worker -o name
  if [[ -n "$(replicas_of "$NAMESPACE" deployment/api)" ]]; then
    kube scale deployment/api --replicas=0
    wait_until_gone 'the API pods' get pods -l app.kubernetes.io/name=api -o name
  fi
}

restore_db() {
  local db=$1 dump=$2
  # The owners in the dump are kept (no --no-owner): the application's role must own its tables again.
  # Single quotes are deliberate: the postgres container expands its own password.
  # shellcheck disable=SC2016
  kube exec -i postgres-0 -- \
    sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_restore --clean --if-exists --username="$POSTGRES_USER" --dbname='"$db" \
    <"$dump"
}

restore_cluster() { # ARCHIVE
  local archive=$1 name stamp
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  # The identity services use the same Postgres.
  for name in zitadel openfga; do
    [[ -z "$(replicas_of iam "deployment/$name")" ]] || kubectl_for_profile -n iam scale "deployment/$name" --replicas=0
  done
  kube scale statefulset/postgres --replicas=0
  wait_until_gone Postgres get pod postgres-0 --ignore-not-found -o name
  kube delete pod postgres-restore --ignore-not-found --wait=true
  kube apply -f - <"${REPO_ROOT}/deploy/k8s/restore-pod.yaml"
  if ! { kube wait --for=condition=Ready pod/postgres-restore --timeout=5m \
    && kube exec -i postgres-restore -- sh -c "$(cat "${REPO_ROOT}/deploy/k8s/cluster-restore.sh")" cluster-restore \
      /var/lib/postgresql/data "$stamp" <"$archive"; }; then
    kube delete pod postgres-restore --ignore-not-found --wait=true || true
    printf 'The cluster backup was not restored. Postgres stays stopped, its previous data directory is in place unless the message above says otherwise. Fix the cause and run the restore again.\n' >&2
    return 1
  fi
  kube delete pod postgres-restore --ignore-not-found --wait=true
  kube scale statefulset/postgres --replicas=1
  kube rollout status statefulset/postgres --timeout=15m
  allow_replication_connections
  for name in zitadel openfga; do
    [[ -z "$(replicas_of iam "deployment/$name")" ]] \
      || kubectl_for_profile -n iam scale "deployment/$name" --replicas="$(recorded_replicas "iam:deployment/$name")"
  done
}

# Runs `eap_worker.restore_quiesce` as a Job in the API's image and prints its log. LOG, when given, keeps a copy.
run_quiesce_job() { # IMAGE COMMAND [LOG]
  local image=$1 command=$2 log=${3:-} manifest started=$SECONDS status
  manifest=$(<"${REPO_ROOT}/deploy/k8s/restore-job.yaml")
  manifest=${manifest//@@IMAGE@@/$image}
  manifest=${manifest//@@COMMAND@@/$command}
  kube delete job restore-quiesce --ignore-not-found --wait=true
  kube apply -f - <<<"$manifest"
  while true; do
    status=$(kube get job restore-quiesce -o 'jsonpath={.status.succeeded} {.status.failed}') || status=""
    case "$status" in
      [1-9]*) break ;;
      *[1-9]*)
        kube logs job/restore-quiesce >&2 || true
        return 1
        ;;
    esac
    ((SECONDS - started < wait_timeout)) || {
      printf 'Timed out after %s seconds waiting for the restore-quiesce Job.\n' "$wait_timeout" >&2
      kube logs job/restore-quiesce >&2 || true
      return 1
    }
    sleep "$poll"
  done
  if [[ -n "$log" ]]; then
    (umask 077; mkdir -p -- "$(dirname -- "$log")"; kube logs job/restore-quiesce >"$log")
    cat -- "$log"
  else
    kube logs job/restore-quiesce
  fi
}

quiesce() { # IMAGE
  local report replicas name
  report="$(backup_directory)/restore-report-$(date -u +%Y%m%dT%H%M%SZ).log"
  kube rollout status statefulset/postgres --timeout=15m
  if ! run_quiesce_job "$1" 'eap-entrypoint migrate; exec eap-entrypoint run python -m eap_worker.restore_quiesce enter' "$report"; then
    printf 'THE QUIESCE FAILED: the workers and the API stay stopped. Fix the cause, then run %s quiesce.\n' "$0" >&2
    return 1
  fi
  kube delete configmap "$backup_marker" --ignore-not-found >/dev/null
  # The API (read-only while quiesced) and Studio, to read the report and look around.
  for name in api studio; do
    [[ -n "$(replicas_of "$NAMESPACE" "deployment/$name")" ]] || continue
    replicas=$(recorded_replicas "$NAMESPACE:deployment/$name")
    ((replicas > 0)) || replicas=1
    kube scale "deployment/$name" --replicas="$replicas"
  done
  printf 'The platform is quiesced: no worker runs, the API refuses changes, schedules and webhooks are paused.\nThe report is in %s.\nCheck what it lists against the outside world, then run: %s release\n' \
    "$report" "$0"
}

release() { # [--keep-schedules-paused]
  local image entry target replicas current started=0 command='exec eap-entrypoint run python -m eap_worker.restore_quiesce release'
  [[ -z "${1:-}" ]] || command+=" $1"
  image=$(quiesce_image) || exit 1
  printf 'Release the restored platform? Workers start, changes and webhooks are accepted, and schedules go on from now. Type release to continue: '
  read -r confirmation
  [[ "$confirmation" == release ]] || { printf 'Cancelled.\n'; exit 1; }
  run_quiesce_job "$image" "$command" || {
    printf 'The release failed: the platform stays quiesced and no worker was started.\n' >&2
    exit 1
  }
  for entry in $(recorded_workloads); do
    target=${entry%=*} replicas=${entry##*=}
    [[ "$target" == "$NAMESPACE":statefulset/worker* ]] || continue
    ((replicas > 0)) || continue
    kube scale "${target#*:}" --replicas="$replicas"
    started=1
  done
  if ((!started)); then
    current=$(worker_set_of "$(current_app_version)")
    kube scale "statefulset/$current" --replicas=1
  fi
  kube delete configmap "$restore_marker" --ignore-not-found >/dev/null
  printf 'Released. Run deploy/scripts/up.sh to restore public access and anything else that was stopped.\n'
}

# ---- Arguments --------------------------------------------------------------------------------------------------------

command="" APP_SPEC="" DBOS_SPEC="" CLUSTER_SPEC="" release_option=""
case "${1:-}" in
  quiesce|status)
    command=$1
    (($# == 1)) || { usage; exit 64; }
    ;;
  release)
    command=release
    if (($# == 2)) && [[ "$2" == --keep-schedules-paused ]]; then
      release_option=$2
    elif (($# != 1)); then
      usage
      exit 64
    fi
    ;;
  *)
    command=restore
    while (($#)); do
      case "$1" in
        --app) APP_SPEC=${2:?missing path after --app}; shift 2 ;;
        --dbos) DBOS_SPEC=${2:?missing path after --dbos}; shift 2 ;;
        --cluster) CLUSTER_SPEC=${2:?missing path after --cluster}; shift 2 ;;
        *) usage; exit 64 ;;
      esac
    done
    if [[ -n "$CLUSTER_SPEC" ]]; then
      [[ -z "$APP_SPEC$DBOS_SPEC" ]] || { usage; exit 64; }
    elif [[ -z "$APP_SPEC" || -z "$DBOS_SPEC" ]]; then
      usage
      exit 64
    fi
    ;;
esac

require_command kubectl
guard_contexts

case "$command" in
  status)
    image=$(quiesce_image) || exit 1
    run_quiesce_job "$image" 'exec eap-entrypoint run python -m eap_worker.restore_quiesce status'
    ;;
  release)
    release "$release_option"
    ;;
  quiesce)
    image=$(quiesce_image) || exit 1
    refuse_during_a_backup
    mark_restore
    stop_writers
    quiesce "$image"
    ;;
  restore)
    if [[ -n "$CLUSTER_SPEC" ]]; then
      CLUSTER=$(resolve_cluster "$CLUSTER_SPEC") || exit 1
      what="the whole Postgres cluster from ${CLUSTER}? This replaces every database"
    else
      APP_DUMP=$(resolve_dump eap_app "$APP_SPEC") || exit 1
      DBOS_DUMP=$(resolve_dump eap_dbos "$DBOS_SPEC") || exit 1
      what="eap_app from ${APP_DUMP} and eap_dbos from ${DBOS_DUMP}? This replaces objects in both databases"
    fi
    printf 'Restore %s, and cancels every run that was under way at the backup point. Type restore to continue: ' "$what"
    read -r confirmation
    if [[ "$confirmation" != "restore" ]]; then
      printf 'Cancelled.\n'
      exit 1
    fi
    image=$(quiesce_image) || exit 1
    refuse_during_a_backup
    if [[ -z "$CLUSTER_SPEC" ]]; then
      list_dump "$APP_DUMP"
      list_dump "$DBOS_DUMP"
    fi
    mark_restore
    stop_writers
    if [[ -n "$CLUSTER_SPEC" ]]; then
      restore_cluster "$CLUSTER"
      printf 'Restored the Postgres cluster.\n'
    else
      restore_db eap_app "$APP_DUMP"
      restore_db eap_dbos "$DBOS_DUMP"
      printf 'Restored eap_app and eap_dbos.\n'
    fi
    quiesce "$image"
    ;;
esac
