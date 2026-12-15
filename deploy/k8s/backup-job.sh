#!/bin/sh
# The nightly backup:
#   - custom-format dumps of eap_dbos and eap_app, plus zitadel and openfga when their passwords are in the job's
#     environment (the identity services are optional): one snapshot per database, taken one after the other;
#   - cluster-<stamp>.tar: a physical backup of the whole cluster with its WAL (pg_basebackup), every database at one
#     point. This is the one to restore after a loss.
# A new pod often sees "connection refused" because kube-router REJECTs it
# until that pod's NetworkPolicy is programmed. Postgres can also still be
# starting. Wait before creating a file, and publish only after pg_restore --list.
set -eu

backup_dir=${BACKUP_DIR:-/backups}
# Names this run's partial files. Two jobs can run at once (the nightly one and one created by hand), and each must
# only ever remove its own: deleting every *.partial made both jobs fail on 2026-11-26. The pod name is the hostname.
run_id=${BACKUP_RUN_ID:-$(hostname)-$$}

# A VM file share can keep a deleted file's space until the guest forgets the file; emptying it first frees the space
# now. Use these for every backup file that is being deleted, never for one that is kept. A file with other hard links
# is only unlinked, so another copy keeps its data.
remove_file() { # FILE
  if [ -n "$(find "$1" -maxdepth 0 -type f -links 1 2>/dev/null)" ]; then (: >"$1") 2>/dev/null || true; fi
  rm -f -- "$1"
}
remove_tree() { # PATH: a file or a directory
  if [ -d "$1" ]; then
    find "$1" -type f -links 1 | while IFS= read -r inner; do (: >"$inner") 2>/dev/null || true; done
    rm -rf -- "$1"
  else
    remove_file "$1"
  fi
}

# This run's partials, and those a killed run left behind (not written to for a day).
cleanup() {
  for path in "$backup_dir"/*.dump."$run_id".partial "$backup_dir"/cluster-*.tar."$run_id".partial \
    "$backup_dir"/cluster-*.tar."$run_id".partial.d; do
    [ -e "$path" ] || continue
    remove_tree "$path"
  done
  find "$backup_dir" -maxdepth 1 -type f -name '*.partial' -mmin +1440 | while IFS= read -r stale; do
    remove_file "$stale"
  done
  find "$backup_dir" -maxdepth 1 -type d -name 'cluster-*.partial.d' -mmin +1440 | while IFS= read -r stale; do
    remove_tree "$stale"
  done
}

# up.sh mounts the ConfigMap deploy-in-progress here while it deploys. A dump holds ACCESS SHARE on every table, which
# fails the deploy's migration, so wait for the marker to go. It carries its expiry (epoch seconds): a deploy that died
# without removing it cannot stop backups for good.
wait_for_deploy() {
  marker="${BACKUP_DEPLOY_MARKER_DIR:-/deploy-marker}/expires-at"
  wait_timeout=${BACKUP_DEPLOY_WAIT:-5400}
  wait_deadline=$(( $(date +%s) + wait_timeout ))
  reported=0
  while [ -f "$marker" ]; do
    expires=$(cat "$marker" 2>/dev/null || true)
    case "$expires" in
      ''|*[!0-9]*)
        printf 'The deploy marker holds no expiry time; ignoring it.\n' >&2
        return 0
        ;;
    esac
    now=$(date +%s)
    if [ "$now" -ge "$expires" ]; then
      printf 'The deploy marker has expired (its deploy never finished); backing up.\n' >&2
      return 0
    fi
    if [ "$now" -ge "$wait_deadline" ]; then
      printf 'A deploy is still in progress after %ss; not backing up now. The Job retries.\n' "$wait_timeout" >&2
      return 1
    fi
    if [ "$reported" = 0 ]; then
      printf 'A deploy is in progress; waiting for it to finish before the dump.\n' >&2
      reported=1
    fi
    sleep "${BACKUP_DEPLOY_POLL:-10}"
  done
}

wait_for_postgres() {
  ready_timeout=${BACKUP_READY_TIMEOUT:-60}
  deadline=$(( $(date +%s) + ready_timeout ))
  delay=1
  attempt=0
  while :; do
    now=$(date +%s)
    if [ "$now" -ge "$deadline" ]; then
      printf 'Timed out after %ss waiting for Postgres at postgres:5432. The usual cause is kube-router rejecting the new pod until its NetworkPolicy is programmed; Postgres may also still be starting.\n' "$ready_timeout" >&2
      return 1
    fi
    attempt=$((attempt + 1))
    if pg_isready -h postgres -p 5432 -U eap_app -d eap_app -q -t 2; then
      return 0
    fi
    printf 'Postgres is not accepting connections yet (attempt %s); retrying.\n' "$attempt" >&2
    sleep "$delay"
    if [ "$delay" -lt 8 ]; then
      delay=$((delay * 2))
    fi
  done
}

# One job dumps at a time (the nightly one, one created by hand, a retry): two dumps at once double the load and hold
# their table locks for longer. The lock is on a file in the shared backup directory, and the kernel drops it with the
# process, however that ends, so there is no stale lock to clean up.
lock_backups() {
  lock_wait=${BACKUP_LOCK_WAIT:-3600}
  exec 9>"${backup_dir}/.backup.lock"
  if flock -n 9; then
    return 0
  fi
  printf 'Another backup job is dumping; waiting up to %ss for it.\n' "$lock_wait" >&2
  flock -w "$lock_wait" 9 || {
    printf 'Another backup job still holds the lock after %ss; giving up.\n' "$lock_wait" >&2
    return 1
  }
}

publish_dump() {
  db=$1
  user=$2
  # sh has no local variables: a name main() also holds (app_password) would change what the next dump logs in with.
  dump_password=$3
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  final="${backup_dir}/${db}-${stamp}.dump"
  partial="${final}.${run_id}.partial"
  rc=0
  PGPASSWORD="$dump_password" pg_dump --format=custom --host=postgres --username="$user" --dbname="$db" --file="$partial" || rc=$?
  if [ "$rc" -ne 0 ]; then
    printf 'pg_dump of %s failed (exit %s); its own message is above. Exit 137 means the container was killed (memory).\n' "$db" "$rc" >&2
    return "$rc"
  fi
  if ! pg_restore --list "$partial" >/dev/null 2>&1; then
    printf 'pg_restore --list failed for %s; not publishing a backup.\n' "$partial" >&2
    return 1
  fi
  mv -- "$partial" "$final"
}

# A physical copy of the whole cluster at one point in time: pg_basebackup streams the WAL written while it copies
# (a temporary replication slot keeps it), so restoring the archive recovers every database to the same instant. The
# archive is published only when each part reads back. It connects as the cluster's superuser over the replication
# protocol (up.sh adds that line to pg_hba.conf).
publish_cluster() {
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  final="${backup_dir}/cluster-${stamp}.tar"
  partial="${final}.${run_id}.partial"
  work="${partial}.d"
  rc=0
  PGPASSWORD="$POSTGRES_PASSWORD" pg_basebackup --host=postgres --username="${BACKUP_PG_USER:-eap_admin}" \
    --pgdata="$work" --format=tar --wal-method=stream --compress=client-gzip:1 --checkpoint=fast --no-password || rc=$?
  if [ "$rc" -ne 0 ]; then
    printf 'pg_basebackup failed (exit %s); its own message is above. "no pg_hba.conf entry" means up.sh has not run since this backup was added.\n' "$rc" >&2
    remove_tree "$work"
    return "$rc"
  fi
  for part in "$work"/*; do
    case "${part##*/}" in
      base.tar.gz|pg_wal.tar.gz)
        gzip -t "$part" || {
          printf '%s of the cluster backup does not read back; not publishing it.\n' "${part##*/}" >&2
          remove_tree "$work"
          return 1
        }
        ;;
      backup_manifest) ;;
      *)
        printf 'pg_basebackup wrote %s: a tablespace, which the restore does not handle; not publishing the backup.\n' "${part##*/}" >&2
        remove_tree "$work"
        return 1
        ;;
    esac
  done
  # tar fails on a missing part, so a published archive always has all three.
  if ! tar -cf "$partial" -C "$work" base.tar.gz pg_wal.tar.gz backup_manifest || ! listable_cluster "$partial"; then
    printf 'Could not assemble the cluster backup; not publishing it.\n' >&2
    remove_tree "$work"; remove_tree "$partial"
    return 1
  fi
  remove_tree "$work"
  mv -- "$partial" "$final"
}

listable_cluster() {
  members=$(tar -tf "$1" 2>/dev/null) || return 1
  for member in base.tar.gz pg_wal.tar.gz backup_manifest; do
    printf '%s\n' "$members" | grep -qx "$member" || return 1
  done
}

# Lexical order matches the UTC stamp in the file name. The last success is newest.
newest_valid() {
  db=$1
  newest=
  for file in "$backup_dir"/"$db"-*."$(suffix_of "$db")"; do
    [ -f "$file" ] || continue
    [ -s "$file" ] || continue
    case "$file" in
      *.partial) continue ;;
    esac
    if [ "$db" = cluster ]; then
      if listable_cluster "$file"; then newest=$file; fi
    elif pg_restore --list "$file" >/dev/null 2>&1; then
      newest=$file
    fi
  done
  printf '%s\n' "$newest"
}

suffix_of() {
  if [ "$1" = cluster ]; then printf 'tar\n'; else printf 'dump\n'; fi
}

# Drop dumps and cluster archives older than BACKUP_RETENTION_DAYS (default 30; backup.yaml sets it). Never delete the
# newest dump that pg_restore can list. Partials are not backups.
retain() {
  days=${BACKUP_RETENTION_DAYS:-30}
  case "$days" in
    ''|*[!0-9]*)
      printf 'BACKUP_RETENTION_DAYS must be a non-negative integer.\n' >&2
      return 1
      ;;
  esac
  # `find -mtime +N` truncates the age to whole days, so +1 means older than 48 h and the previous night's dump
  # would survive. Use minutes: N days minus a 2 h tolerance for run-time jitter, so with N=1 the dump of the
  # night before (about 24 h old) goes at the next run and only the newest remains.
  cutoff=$((days * 1440 - 120))
  [ "$cutoff" -ge 0 ] || cutoff=0
  cleanup
  for db in eap_app eap_dbos zitadel openfga cluster; do
    keep=$(newest_valid "$db")
    find "$backup_dir" -maxdepth 1 -type f -name "${db}-*.$(suffix_of "$db")" -mmin "+${cutoff}" | while IFS= read -r old; do
      [ -n "$old" ] || continue
      if [ -n "$keep" ] && [ "$old" = "$keep" ]; then
        continue
      fi
      remove_file "$old"
    done
  done
}

main() {
  umask 077
  mkdir -p -- "$backup_dir"
  # Provided by the CronJob secret. set -u exits if either is missing.
  app_password=$EAP_APP_DATABASE_PASSWORD
  dbos_password=$EAP_DBOS_DATABASE_PASSWORD
  trap cleanup EXIT
  cleanup
  # In this order: a job waiting for a deploy must not hold the lock that an older job, which the deploy waits for,
  # is queued on.
  wait_for_deploy
  lock_backups
  wait_for_postgres
  # eap_dbos first: the side-effect ledger (eap_app) is then at least as new as the DBOS checkpoints, which is the order
  # a crash leaves behind. Only the cluster archive below is one point in time.
  publish_dump eap_dbos eap_dbos "$dbos_password"
  publish_dump eap_app eap_app "$app_password"
  # Optional: present only when the deploy Secret carries the identity services' database passwords.
  if [ -n "${ZITADEL_DB_PASSWORD-}" ]; then
    publish_dump zitadel zitadel "$ZITADEL_DB_PASSWORD"
  fi
  if [ -n "${OPENFGA_DB_PASSWORD-}" ]; then
    publish_dump openfga openfga "$OPENFGA_DB_PASSWORD"
  fi
  publish_cluster
  retain
}

if [ "${BACKUP_SKIP_MAIN:-}" != 1 ]; then
  main
fi
