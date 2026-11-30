#!/bin/sh
# Replaces the Postgres data directory with a physical backup of the cluster (backup-job.sh, cluster-<stamp>.tar), read
# from stdin. restore.sh runs it in the postgres-restore pod, on the data volume, while Postgres is stopped:
#
#   sh cluster-restore.sh DATA_DIR STAMP <cluster-<stamp>.tar
#
# The copy is unpacked beside the live directory and checked against its manifest (pg_verifybackup: every file, and the
# WAL that makes it consistent). Only then are the two exchanged; the replaced directory is kept as
# pgdata.before-restore-STAMP. A failure leaves the live directory as it was.
set -eu

data=${1:?data directory}
stamp=${2:?stamp}
pgdata="$data/pgdata"
staging="$data/restore-staging"
kept="$data/pgdata.before-restore-$stamp"

if [ -e "$kept" ]; then
  printf '%s exists already; nothing was changed.\n' "$kept" >&2
  exit 1
fi

umask 077
rm -rf -- "$staging"
trap 'rm -rf -- "$staging"' EXIT
mkdir -p -- "$staging/archive" "$staging/pgdata"
tar -xf - -C "$staging/archive"
tar -xzf "$staging/archive/base.tar.gz" -C "$staging/pgdata"
mkdir -p -- "$staging/pgdata/pg_wal"
tar -xzf "$staging/archive/pg_wal.tar.gz" -C "$staging/pgdata/pg_wal"
pg_verifybackup --manifest-path="$staging/archive/backup_manifest" "$staging/pgdata"
rm -rf -- "$staging/archive"
chmod 700 "$staging/pgdata"
if [ -d "$pgdata" ]; then
  mv -- "$pgdata" "$kept"
  printf 'The replaced data directory is kept as %s.\n' "$kept"
fi
mv -- "$staging/pgdata" "$pgdata"
printf 'The data directory now holds the backup.\n'
