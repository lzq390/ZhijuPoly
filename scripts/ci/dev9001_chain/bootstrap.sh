#!/bin/bash
# Invoked only by chain-pg.sh inside its read-only, disconnected container.
set -euo pipefail
umask 077
[[ -e /.dockerenv && "$EUID" == 0 && "$PWD" == /repo && -d /exchange ]]
[[ "$(ls /sys/class/net)" == lo && -z "$(find /m2pg /exchange -mindepth 1 -print -quit)" ]]
for path in /m2pg /tmp; do grep -q " $path tmpfs " /proc/mounts; done
PYTHON=/ci-venv/bin/python
PG_BIN=/usr/lib/postgresql/16/bin
WORK="$(mktemp -d /tmp/dev9001.XXXXXXXX)"
as_server() { runuser -u postgres -- "$@"; }
cleanup() {
    local status=$? db_stop=0 files=0
    trap - EXIT
    if [[ -f $WORK/pg/data/postmaster.pid ]]; then
        as_server "$PG_BIN/pg_ctl" -D "$WORK/pg/data" -m fast -w stop >/dev/null || db_stop=$?
    else
        db_stop=1
    fi
    rm -rf -- "$WORK" || files=$?
    printf 'PG shutdown runner=%d database=%d files=%d\n' "$status" "$db_stop" "$files"
    exit "$((status || db_stop || files))"
}
trap cleanup EXIT
chmod 0711 "$WORK"
mkdir -m 0700 "$WORK/cred" "$WORK/home" "$WORK/pg"
"$PYTHON" -I -B - "$WORK/cred" <<'PY'
from pathlib import Path
import secrets
import sys

for name in ("admin", "api", "auth", "service", "cutover", "router"):
    with (Path(sys.argv[1]) / name).open("x") as f:
        f.write(secrets.token_urlsafe(40) + "\n")
PY

install -m 0400 "$WORK/cred/admin" "$WORK/pg/admin-pw"
printf 'local all all scram-sha-256\n' >"$WORK/pg/pg_hba.conf"
chown -R postgres: "$WORK/pg" /m2pg
chmod 0711 /m2pg
as_server "$PG_BIN/initdb" -D "$WORK/pg/data" -U m2_admin --no-locale --encoding=UTF8 \
    --pwfile="$WORK/pg/admin-pw" --auth-local=scram-sha-256 --auth-host=scram-sha-256 \
    >"$WORK/initdb.log" 2>&1
pg_options="-c listen_addresses= -c unix_socket_directories=/m2pg -c hba_file=$WORK/pg/pg_hba.conf"
if [[ ${DEV9001_CHAIN_TWENTY:-0} == 1 ]]; then
    pg_options+=" -c max_connections=160"
fi
as_server "$PG_BIN/pg_ctl" -D "$WORK/pg/data" -l "$WORK/pg/server.log" -w -t 60 \
    -o "$pg_options" \
    start >/dev/null
"$PG_BIN/postgres" --version

# Keep passwords out of argv, bind mounts and persistent logs. Never inherit host DSNs.
env -i PATH="$PATH" HOME="$WORK/home" TMPDIR="$WORK/home" LANG=C.UTF-8 \
    PYTHONPATH=/repo/backend:/repo PYTHONDONTWRITEBYTECODE=1 \
    OPENSCIENCE_M2_ENVIRONMENT=dev-m1 DEV9001_DISPOSABLE_CI=1 \
    DEV9001_CHAIN_HTTP="${DEV9001_CHAIN_HTTP:-0}" DEV9001_BACKING_UUID="$DEV9001_BACKING_UUID" DEV9001_CHAIN_TG="${DEV9001_CHAIN_TG:-0}" \
    DEV9001_CHAIN_TWENTY="${DEV9001_CHAIN_TWENTY:-0}" DEV9001_CHAIN_POOLED="${DEV9001_CHAIN_POOLED:-0}" \
    DEV9001_CHAIN_MIXED="${DEV9001_CHAIN_MIXED:-0}" DEV9001_CHAIN_SOAK="${DEV9001_CHAIN_SOAK:-0}" \
    DEV9001_CHAIN_COMPACT_API="${DEV9001_CHAIN_COMPACT_API:-0}" \
    DEV9001_CHAIN_BUSINESS="${DEV9001_CHAIN_BUSINESS:-0}" \
    DEV9001_CHAIN_BUSINESS_NINE="${DEV9001_CHAIN_BUSINESS_NINE:-0}" \
    DEV9001_CHAIN_SMOKE="${DEV9001_CHAIN_SMOKE:-0}" \
    DEV9001_CHAIN_AUTH_POOL="${DEV9001_CHAIN_AUTH_POOL:-8}" \
    DEV9001_CHAIN_JOINT="${DEV9001_CHAIN_JOINT:-0}" \
    DEV9001_CHAIN_EXTRA="${DEV9001_CHAIN_EXTRA:-0}" \
    DEV9001_CHAIN_CONTINUOUS="${DEV9001_CHAIN_CONTINUOUS:-0}" \
    DEV9001_CHAIN_NINE="${DEV9001_CHAIN_NINE:-0}" \
    DEV9001_CHAIN_CATALOG="${DEV9001_CHAIN_CATALOG:-0}" \
    DEV9001_CHAIN_PARALLEL_METERING="${DEV9001_CHAIN_PARALLEL_METERING:-0}" \
    DEV9001_CHAIN_ASSISTANT="${DEV9001_CHAIN_ASSISTANT:-0}" \
    /bin/bash -seu -- "$WORK" "$PYTHON" <<'BOOT'
work=$1
python=$2
dsn() {
    printf 'host=/m2pg dbname=nexpoly_m2_dev user=m2_%s password=%s' "$1" "$(<"$work/cred/$1")"
}
export APP_POSTGRES_DSN="$(dsn api)" AUTH_POSTGRES_DSN="$(dsn auth)" \
    APP_SERVICE_POSTGRES_DSN="$(dsn service)" OPENSCIENCE_M2_ADMIN_DSN="$(dsn admin)" \
    OPENSCIENCE_M2_PASSWORD_A_FILE="$work/cred/cutover" OPENSCIENCE_M2_ROUTER_TOKEN_FILE="$work/cred/router" \
    OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 \
    CUDA_VISIBLE_DEVICES="" NVIDIA_VISIBLE_DEVICES=void HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
"$python" - <<'PY'
import os
import psycopg
with psycopg.connect(os.environ["OPENSCIENCE_M2_ADMIN_DSN"], dbname="postgres",
                     autocommit=True, connect_timeout=3) as conn:
    assert conn.execute("""
        SELECT session_user, current_database(), inet_server_addr(), current_setting('listen_addresses'),
               current_setting('unix_socket_directories'), current_setting('server_version_num')::int / 10000
    """).fetchone() == ("m2_admin", "postgres", None, "", "/m2pg", 16)
    conn.execute("CREATE DATABASE nexpoly_m2_dev")
PY
# Reuse the platform's actual through-0026 migrations. Do not run any candidate seed.
"$python" ops/openscience-per-user-dev/m2_database.py >"$work/migration.log" 2>&1 ||
    { echo 'Disposable platform migration failed' >&2; exit 1; }
if [[ "$DEV9001_CHAIN_ASSISTANT" == 1 ]]; then
    [[ "$DEV9001_CHAIN_HTTP" == 0 && "$DEV9001_CHAIN_TG" == 1 && -S /m4provider/model.sock && -d /m3generations ]]
    export M4_LOCAL_MODEL=qwen2.5-7b-instruct
else
    [[ "$DEV9001_CHAIN_ASSISTANT" == 0 ]]
fi
if [[ "$DEV9001_CHAIN_TG" == 1 ]]; then
    export USAGE_ENTITLEMENTS_ENABLED=true USAGE_ENTITLEMENTS_ALLOW_EXAMPLE=true \
        USAGE_ENTITLEMENTS_POLICY_FILE=/tg-policy.json USAGE_METERING_ENABLED=true RF_PREDICTION_SINGLE_ROW=1
    if [[ "$DEV9001_CHAIN_TWENTY" == 1 && "$DEV9001_CHAIN_ASSISTANT" == 1 ]]; then
        # The router owns authenticated delegation FIFO. The portal FIFO
        # requires a browser cookie that must never enter a native request.
        export RF_PREDICTION_NUMERIC_PROCESSES=8
        if [[ "$DEV9001_CHAIN_MIXED" == 1 ]]; then
            export RF_PREDICTION_REUSE_IPC_POLYNOMIAL=1 RF_PREDICTION_TREE_KERNEL=1
        fi
    elif [[ "$DEV9001_CHAIN_TWENTY" == 1 ]]; then
        export RF_PREDICTION_NUMERIC_PROCESSES=8 RF_PREDICTION_QUEUE_CAPACITY=12 \
            RF_PREDICTION_DISPATCH_LIMIT=8 RF_PREDICTION_SPLIT=1 RF_PREDICTION_EARLY_HANDOFF=1 \
            RF_PREDICTION_QUEUE_TIMEOUT_SECONDS=120
        if [[ "$DEV9001_CHAIN_HTTP" == 1 && "$DEV9001_CHAIN_POOLED" == 1 ]]; then
            # Match the candidate even in the browser-only Tg run. Set these
            # before importing the queue, worker or accounting modules.
            export RF_PREDICTION_REUSE_IPC_POLYNOMIAL=1 RF_PREDICTION_TREE_KERNEL=1 \
                RF_PREDICTION_PARALLEL_METERING=1
        fi
    fi
fi
exec "$python" -u scripts/ci/dev9001_chain/serve.py
BOOT
