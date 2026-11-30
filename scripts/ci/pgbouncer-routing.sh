#!/usr/bin/env bash
# Runs tests/pooling against a throwaway Postgres with PgBouncer in front of it: the same image and start script as
# deploy/k8s/pgbouncer.yaml. Needs Docker and the workspace (`uv sync --all-packages`). Both containers and their
# network are removed on exit. Nothing else on the machine is touched.
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
name="eap-pooling-$$"
postgres_image=$(awk '$1 == "image:" && $2 ~ /^pgvector\// {print $2; exit}' "$root/deploy/k8s/postgres.yaml")
pooler_image=$(awk '$1 == "image:" && $2 ~ /pgbouncer/ {print $2; exit}' "$root/deploy/k8s/pgbouncer.yaml")
[[ -n "$postgres_image" && -n "$pooler_image" ]] || { printf 'Could not read the images from deploy/k8s.\n' >&2; exit 1; }

cleanup() {
  docker rm -f -v "${name}-pgbouncer" "${name}-postgres" >/dev/null 2>&1 || true
  docker network rm "$name" >/dev/null 2>&1 || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

wait_for() { # DESCRIPTION COMMAND...
  local what=$1 started=$SECONDS
  shift
  until "$@" >/dev/null 2>&1; do
    ((SECONDS - started < 90)) || { printf 'Timed out waiting for %s.\n' "$what" >&2; exit 1; }
    sleep 1
  done
}

host_port() { # CONTAINER PORT
  docker port "$1" "$2/tcp" | head -n1 | sed 's/.*://'
}

# The passwords are those of the development database (infrastructure/docker): local, throwaway, loopback only.
docker network create "$name" >/dev/null
docker run -d --name "${name}-postgres" --network "$name" --network-alias postgres -p 127.0.0.1::5432 --shm-size 256m \
  -e POSTGRES_USER=eap_admin -e POSTGRES_PASSWORD=eap_admin_password -e POSTGRES_DB=postgres \
  -v "$root/infrastructure/docker/init-scripts:/docker-entrypoint-initdb.d:ro" \
  "$postgres_image" postgres -c max_connections=300 >/dev/null
# Over TCP: the temporary server of the first start listens on the socket only.
wait_for Postgres docker exec "${name}-postgres" pg_isready -h 127.0.0.1 -U eap_app -d eap_app

docker run -d --name "${name}-pgbouncer" --network "$name" -p 127.0.0.1::6432 --user 70:70 --read-only --tmpfs /tmp \
  -e EAP_APP_DATABASE_PASSWORD=eap_app_password \
  -v "$root/deploy/k8s/pgbouncer-start.sh:/scripts/pgbouncer-start.sh:ro" \
  --entrypoint sh "$pooler_image" /scripts/pgbouncer-start.sh >/dev/null
# The query up.sh runs at every deploy. Single quotes are deliberate: the pooler's container expands the password.
# shellcheck disable=SC2016
wait_for PgBouncer docker exec "${name}-pgbouncer" sh -c \
  'PGPASSWORD="$EAP_APP_DATABASE_PASSWORD" PGCONNECT_TIMEOUT=5 timeout 10 psql -h 127.0.0.1 -p 6432 -U eap_app -d eap_app -v ON_ERROR_STOP=1 -tAc "SELECT 1"'

postgres_port=$(host_port "${name}-postgres" 5432)
export EAP_TEST_POOLING_DATABASE_URL="postgresql+psycopg://eap_app:eap_app_password@127.0.0.1:${postgres_port}/eap_app"
export EAP_TEST_POOLING_DBOS_URL="postgresql://eap_dbos:eap_dbos_password@127.0.0.1:${postgres_port}/eap_dbos"
EAP_TEST_POOLING_POOLER="127.0.0.1:$(host_port "${name}-pgbouncer" 6432)"
export EAP_TEST_POOLING_POOLER

cd "$root"
# Migrations run directly against Postgres, as the migrate Job does.
EAP_DATABASE_URL="$EAP_TEST_POOLING_DATABASE_URL" uv run alembic -c packages/db/alembic.ini upgrade head >/dev/null
uv run pytest -q -p no:eap_db -rs tests/pooling "$@"
