#!/usr/bin/env bash
# Conformance suite: brings up a THROWAWAY stack, runs every case against it, tears it down.
#
# What it does (docs: conformance/README.md):
#   1. Postgres (pgvector image, the repository's init script) in a container on a free port, migrated to head.
#   2. The API (restartable: worker) and ONE worker, both started with the target file's environment.
#   3. Pass 1, parallel:  pytest -n 4 -m "not crash"   (this script owns the worker)
#   4. Stop the worker, wait for it to exit.
#   5. Pass 2, serial:    pytest -m crash              (the plugin owns the worker: arm_crash, await_crash, restarts)
#   6. Pass 3, serial:    the MCP crash case with python-dev-all.yaml (restartable: all; the plugin restarts the API too)
#   7. On exit (trap): every process group is stopped, the container and its volume are removed.
# The exit code is non-zero when any pass failed.
#
# Usage:  bash conformance/run.sh [--external] [-- <extra pytest args for passes 1 and 2>]
#   --external   Run against a stack somebody else runs: CONF_TARGET names the target file. Nothing is started here.
#                Crash cases run only when that target allows restarting (restartable: worker|all), else they are skipped.
# Env:    CONF_KEEP=1 keeps the database container (remove it with `docker rm -f` and `docker volume rm`, names printed).
#         CONF_LOG_DIR (default .dev/conformance) holds the logs.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
cd "$REPO"

EXTERNAL=0
if [[ "${1:-}" == "--external" ]]; then EXTERNAL=1; shift; fi
[[ "${1:-}" == "--" ]] && shift
EXTRA=("$@")

LOG_DIR="${CONF_LOG_DIR:-$REPO/.dev/conformance}"
mkdir -p "$LOG_DIR"
rm -f "$LOG_DIR/tenants.txt"
PG_IMAGE="pgvector/pgvector:0.8.2-pg17-trixie"
PG_CONTAINER="conformance_pg_$$"
PG_VOLUME="conformance_pgdata_$$"
started_pg=0
pids=()

free_port() { python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'; }

stop_pid() {
    local pid="$1"
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 100); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
    kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
}

cleanup() {
    local code=$?
    trap - EXIT INT TERM
    for pid in ${pids[@]+"${pids[@]}"}; do stop_pid "$pid"; done
    if [[ "$started_pg" -eq 1 ]]; then
        if [[ "${CONF_KEEP:-0}" == "1" ]]; then
            echo "kept: docker rm -f $PG_CONTAINER && docker volume rm $PG_VOLUME" >&2
        else
            docker rm -f "$PG_CONTAINER" >/dev/null 2>&1 || true
            docker volume rm "$PG_VOLUME" >/dev/null 2>&1 || true
        fi
    fi
    exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Each service in its own process group (set -m), so a stop reaches uv's children too.
start() {
    local name="$1"; shift
    set -m
    "$@" >"$LOG_DIR/$name.log" 2>&1 &
    LAST_PID=$!
    set +m
    pids+=("$LAST_PID")
}

forget_pid() {
    local keep=()
    for pid in ${pids[@]+"${pids[@]}"}; do [[ "$pid" != "$1" ]] && keep+=("$pid"); done
    pids=(${keep[@]+"${keep[@]}"})
}

wait_http() {
    local url="$1" what="$2" log="$3"
    for _ in $(seq 1 240); do
        if curl -s -o /dev/null -f "$url"; then return 0; fi
        sleep 0.5
    done
    echo "ERROR: $what did not come up ($url)" >&2
    tail -40 "$log" >&2 || true
    return 1
}

wait_line() {
    local line="$1" what="$2" log="$3" pid="$4"
    for _ in $(seq 1 240); do
        if grep -q "$line" "$log" 2>/dev/null; then return 0; fi
        if ! kill -0 "$pid" 2>/dev/null; then break; fi
        sleep 0.5
    done
    echo "ERROR: $what never printed $line" >&2
    tail -40 "$log" >&2 || true
    return 1
}

PYTEST=(uv run --no-sync pytest -p no:eap_db -p no:cacheprovider -q conformance/cases --conformance-dir "$LOG_DIR")
status=0
# pytest exits 5 when -k/-m selected nothing: that is not a failure of this pass
run_pass() {
    local code=0
    "$@" || code=$?
    if [[ "$code" -ne 0 && "$code" -ne 5 ]]; then status=1; fi
}

unset OTEL_EXPORTER_OTLP_ENDPOINT LITELLM_API_KEY EAP_LITELLM_API_KEY EAP_LITELLM_BASE_URL OPENAI_BASE_URL \
      ANTHROPIC_API_KEY EAP_LOKI_URL EAP_CRASH_AT EAP_CRASH_EVENT_KEY EAP_CRASH_MARKER

if [[ "$EXTERNAL" -eq 1 ]]; then
    : "${CONF_TARGET:?--external needs CONF_TARGET (the target file of the stack under test)}"
    echo "== conformance against $CONF_TARGET (external: nothing is started here)"
    run_pass "${PYTEST[@]}" -n 4 -m "not crash" --target "$CONF_TARGET" ${EXTRA[@]+"${EXTRA[@]}"}
    run_pass "${PYTEST[@]}" -m crash --target "$CONF_TARGET" ${EXTRA[@]+"${EXTRA[@]}"}
    exit "$status"
fi

PG_PORT="$(free_port)"
export CONF_API_PORT="$(free_port)"
export CONF_REPO="$REPO"
export CONF_SECRETS_KEY="$(python3 -c 'import base64, os; print(base64.b64encode(os.urandom(32)).decode())')"
export CONF_DATABASE_URL="postgresql+psycopg://eap_app:eap_app_password@127.0.0.1:$PG_PORT/eap_app"
export CONF_DBOS_URL="postgresql://eap_dbos:eap_dbos_password@127.0.0.1:$PG_PORT/eap_dbos"
TARGET="$HERE/targets/python-dev.yaml"
TARGET_ALL="$HERE/targets/python-dev-all.yaml"

echo "== starting Postgres on 127.0.0.1:$PG_PORT (container $PG_CONTAINER)"
started_pg=1
docker run -d --name "$PG_CONTAINER" -p "127.0.0.1:$PG_PORT:5432" \
    -e POSTGRES_USER=eap_admin -e POSTGRES_PASSWORD=eap_admin_password -e POSTGRES_DB=postgres \
    -v "$PG_VOLUME:/var/lib/postgresql/data" \
    "$PG_IMAGE" -c max_connections=200 >/dev/null
ready=0
for _ in $(seq 1 240); do
    # Over TCP: the image's temporary first-start server listens on its socket only.
    if docker exec "$PG_CONTAINER" psql -h 127.0.0.1 -U eap_admin -d postgres -tAc "SELECT 1" >/dev/null 2>&1; then
        ready=1; break
    fi
    sleep 0.5
done
[[ "$ready" -eq 1 ]] || { echo "ERROR: Postgres did not come up" >&2; docker logs "$PG_CONTAINER" 2>&1 | tail -20 >&2; exit 1; }
# The roles and databases come from the repository's init script, piped in (a bind mount of the checkout is not
# visible to a Docker engine that runs in a VM, as on the self-hosted runner).
docker exec -i -e POSTGRES_USER=eap_admin "$PG_CONTAINER" bash -s <"$REPO/infrastructure/docker/init-scripts/01-setup-databases.sh" \
    >"$LOG_DIR/init-db.log" 2>&1 || { tail -20 "$LOG_DIR/init-db.log" >&2; exit 1; }

EAP_DATABASE_URL="$CONF_DATABASE_URL" uv run --no-sync alembic -c packages/db/alembic.ini upgrade head \
    >"$LOG_DIR/migrate.log" 2>&1 || { tail -40 "$LOG_DIR/migrate.log" >&2; exit 1; }

echo "== starting the API on 127.0.0.1:$CONF_API_PORT and one worker (logs: $LOG_DIR)"
start api uv run --no-sync python -m conformance_runner.launch "$TARGET" api
API_PID=$LAST_PID
wait_http "http://127.0.0.1:$CONF_API_PORT/healthz" "the API" "$LOG_DIR/api.log"
start worker uv run --no-sync python -m conformance_runner.launch "$TARGET" worker
WORKER_PID=$LAST_PID
wait_line EAP_WORKER_READY "the worker" "$LOG_DIR/worker.log" "$WORKER_PID"

echo "== pass 1: cases that crash nothing, 4 at a time"
run_pass "${PYTEST[@]}" -n 4 -m "not crash" --target "$TARGET" ${EXTRA[@]+"${EXTRA[@]}"}

echo "== stopping the worker; the plugin owns it from here"
stop_pid "$WORKER_PID"; forget_pid "$WORKER_PID"

echo "== pass 2: crash and restart cases, one at a time"
run_pass "${PYTEST[@]}" -m crash --target "$TARGET" ${EXTRA[@]+"${EXTRA[@]}"}

echo "== pass 3: restartable: all (the plugin restarts the API too)"
stop_pid "$API_PID"; forget_pid "$API_PID"
run_pass "${PYTEST[@]}" -m crash -k mcp-step-crash --target "$TARGET_ALL"

echo "== done: $([[ "$status" -eq 0 ]] && echo PASS || echo FAIL) (logs: $LOG_DIR)"
exit "$status"
