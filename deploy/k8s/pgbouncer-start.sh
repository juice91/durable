#!/bin/sh
# Writes PgBouncer's configuration and starts it (deploy/k8s/pgbouncer.yaml). The eap_app password comes from the
# environment and goes only into the mode-600 userlist in a memory-backed directory: never onto a command line.
#
# Transaction mode, for the application database only. What needs one server session goes to Postgres directly
#: LISTEN, session settings, the DBOS system database and migrations.
set -eu
umask 077

if [ -z "$(printenv EAP_APP_DATABASE_PASSWORD)" ]; then
  echo 'EAP_APP_DATABASE_PASSWORD is not set.' >&2
  exit 64
fi
run_dir=${PGBOUNCER_RUN_DIR:-/tmp/pgbouncer}
mkdir -p "$run_dir"

# In the userlist a double quote is written twice.
password=$(printf '%s' "$EAP_APP_DATABASE_PASSWORD" | sed 's/"/""/g')
printf '"eap_app" "%s"\n' "$password" >"$run_dir/userlist.txt"

# Server connections (docs/configuration.md, "Database connections"): 60, 10 more when clients wait, never over 70.
cat >"$run_dir/pgbouncer.ini" <<CONFIG
[databases]
eap_app = host=${PGBOUNCER_UPSTREAM_HOST:-postgres} port=${PGBOUNCER_UPSTREAM_PORT:-5432} dbname=eap_app

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = 6432
unix_socket_dir =
auth_type = scram-sha-256
auth_file = $run_dir/userlist.txt
pool_mode = transaction
default_pool_size = 60
reserve_pool_size = 10
reserve_pool_timeout = 3
max_db_connections = 70
max_client_conn = 600
query_wait_timeout = 30
server_tls_sslmode = disable
log_connections = 0
log_disconnections = 0
CONFIG

exec pgbouncer "$run_dir/pgbouncer.ini"
