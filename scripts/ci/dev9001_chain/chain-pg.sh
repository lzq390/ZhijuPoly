#!/bin/bash
# CI only. Run from the checkout root. No ports, external database or Docker pulls.
set -euo pipefail
umask 077
repo=$(pwd -P)
[[ "$repo" == "$(git rev-parse --show-toplevel)" && -f "$repo/scripts/ci/dev9001_chain/serve.py" ]]
[[ ${share:?} =~ ^/tmp/d9\.[a-zA-Z0-9_]{8}/pg$ && "$share" == "$(realpath -e "$share")" ]]
for path in "$share" "${share%/*}"; do
    [[ -d "$path" && "$(stat -c %u:%a "$path")" == "$EUID:700" ]]
done
[[ "$EUID" != 0 && -z "$(find "$share" -mindepth 1 -print -quit)" ]]
[[ ${DEV9001_BACKING_UUID:?} =~ ^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$ ]]
[[ ${DEV9001_CHAIN_TG:-0} =~ ^[01]$ && ${DEV9001_CHAIN_TWENTY:-0} =~ ^[01]$ ]]
[[ ${DEV9001_CHAIN_POOLED:-0} =~ ^[01]$ && ${DEV9001_CHAIN_ASSISTANT:-0} =~ ^[01]$ ]]
[[ ${DEV9001_CHAIN_HTTP:-0} =~ ^[01]$ ]]
[[ ${DEV9001_CHAIN_HTTP:-0} == 0 || ${DEV9001_CHAIN_ASSISTANT:-0} == 0 ]]
cidfile="$share/../pg.cid"
[[ ! -e "$cidfile" && ! -L "$cidfile" ]]

venv=$(realpath -e "${CI_VENV:?}")
python=$(readlink "$venv/bin/python")
uv_root=$(dirname "$(dirname "$python")")
[[ -f "$venv/pyvenv.cfg" && -x "$python" && "$python" =~ ^/home/[-a-zA-Z0-9_.]+/\.local/share/uv/python/cpython-3\.11[-a-zA-Z0-9_.]*/bin/python3\.11$ ]]
[[ "$repo$venv$uv_root" != *,* && "$venv" != / ]]
pg=sha256:eb4759788a2182f08257135e61a34f2cfc3c2914079f3465d64ee62350f4d081
args=(--rm --runtime=runc --pull=never --network none --read-only --log-driver=none
    --cidfile "$cidfile" --security-opt no-new-privileges
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=768m,mode=1777
    --tmpfs /m2pg:rw,nosuid,nodev,noexec,size=2m
    --tmpfs /var/lib/postgresql/data:rw,nosuid,nodev,noexec,size=2m
    --mount "type=bind,src=$(realpath -e "$uv_root"),dst=$uv_root,readonly"
    --mount "type=bind,src=$venv,dst=/ci-venv,readonly"
    --mount "type=bind,src=$share,dst=/exchange"
    --env "DEV9001_CHAIN_HTTP=${DEV9001_CHAIN_HTTP:-0}" --env "DEV9001_BACKING_UUID=$DEV9001_BACKING_UUID" --workdir /repo)
if [[ ${DEV9001_CHAIN_TWENTY:-0} == 1 ]]; then
    [[ ${DEV9001_CHAIN_CPUS:-6} =~ ^(6|8)$ ]]
    args+=(--memory=8g --memory-swap=8g --cpus="${DEV9001_CHAIN_CPUS:-6}" --pids-limit=1024 --shm-size=256m
           --env DEV9001_CHAIN_TWENTY=1 --env "DEV9001_CHAIN_POOLED=${DEV9001_CHAIN_POOLED:-0}")
    if [[ ${DEV9001_CHAIN_ASSISTANT:-0} == 0 && -n ${DEV9001_CHAIN_STACK_CORES:-} ]]; then
        [[ ${DEV9001_CHAIN_HTTP:-0} == 1 && ${DEV9001_CHAIN_POOLED:-0} == 1 && ${DEV9001_CHAIN_CPUS:-6} == 8 ]]
        [[ $DEV9001_CHAIN_STACK_CORES =~ ^[0-9]+(,[0-9]+){7}$ ]]
        args+=(--cpuset-cpus="$DEV9001_CHAIN_STACK_CORES" --env DEV9001_CHAIN_COMPACT_API=1)
    fi
else
    args+=(--memory=3g --memory-swap=3g --cpus=3 --pids-limit=240)
fi
if [[ ${DEV9001_CHAIN_ASSISTANT:-0} == 1 ]]; then
    root="${share%/*}"
    [[ ${DEV9001_CHAIN_TG:-0} == 1 && -S "$root/provider/model.sock" ]]
    for path in "$root/provider" "$root/m4receipts" "$root/edge/assistant/generations"; do
        [[ "$path" == "$(realpath -e "$path")" && -d "$path" && "$(stat -c %u "$path")" == "$EUID" ]]
    done
    if [[ ${DEV9001_CHAIN_MIXED:-0} == 1 ]]; then
        [[ ${DEV9001_CHAIN_TWENTY:-0} == 1 && ${DEV9001_CHAIN_POOLED:-0} == 1 && ${DEV9001_CHAIN_CPUS:-6} == 8 ]]
        if [[ -n ${DEV9001_CHAIN_STACK_CORES:-} ]]; then
            [[ $DEV9001_CHAIN_STACK_CORES =~ ^[0-9]+(,[0-9]+){7}$ ]]
            args+=(--cpuset-cpus="$DEV9001_CHAIN_STACK_CORES" --env DEV9001_CHAIN_COMPACT_API=1)
        fi
        [[ ${DEV9001_CHAIN_SOAK:-0} =~ ^[01]$ ]]
        [[ ${DEV9001_CHAIN_AUTH_POOL:-8} =~ ^(8|16)$ ]]
        args+=(--env "DEV9001_CHAIN_AUTH_POOL=${DEV9001_CHAIN_AUTH_POOL:-8}")
        [[ ${DEV9001_CHAIN_CATALOG:-0} =~ ^[01]$ ]]
        [[ ${DEV9001_CHAIN_PARALLEL_METERING:-0} =~ ^[01]$ ]]
        if [[ ${DEV9001_CHAIN_PARALLEL_METERING:-0} == 1 ]]; then
            [[ ${DEV9001_CHAIN_CATALOG:-0} == 1 ]]
            args+=(--env DEV9001_CHAIN_PARALLEL_METERING=1)
        fi
        if [[ ${DEV9001_CHAIN_CATALOG:-0} == 1 ]]; then
            args+=(--env DEV9001_CHAIN_CATALOG=1)
        fi
        args+=(--env DEV9001_CHAIN_MIXED=1 --env "DEV9001_CHAIN_SOAK=${DEV9001_CHAIN_SOAK:-0}")
    fi
    args+=(--env DEV9001_CHAIN_ASSISTANT=1
           --mount "type=bind,src=$root/edge/assistant/generations,dst=/m3generations,readonly"
           --mount "type=bind,src=$root/provider,dst=/m4provider,readonly"
           --mount "type=bind,src=$root/m4receipts,dst=/m4receipts,readonly")
fi
for part in backend ops scripts task_usage gpu_resource config polymer_md contracts workers; do
    [[ "$(realpath -e "$repo/$part")" == "$repo/$part" ]]
    args+=(--mount "type=bind,src=$repo/$part,dst=/repo/$part,readonly")
done
# A read-only bind of the checkout can still change from the host, even
# while Bash is waiting for the last here-document command to finish.
snapshot="${share%/*}/harness"
mkdir -m 0700 "$snapshot"
scripts=(bootstrap.sh serve.py tg.py)
if [[ ${DEV9001_CHAIN_MIXED:-0} == 1 ]]; then
    scripts+=(mixed_gate.py mixed_probe.py mixed_audit.py)
    business=${DEV9001_CHAIN_BUSINESS:-0}
    smoke=${DEV9001_CHAIN_SMOKE:-0}
    nine=${DEV9001_CHAIN_NINE:-0}
    combined=${DEV9001_CHAIN_BUSINESS_NINE:-0}
    [[ "$business$smoke$nine$combined" =~ ^(0000|1000|1100|0010|1011)$ ]]
    if [[ "$business$nine" != 00 ]]; then
        [[ ${DEV9001_CHAIN_SOAK:-0} == 1 && ${DEV9001_CHAIN_PARALLEL_METERING:-0} == 1 ]]
        args+=(--env "DEV9001_CHAIN_BUSINESS=$business" --env "DEV9001_CHAIN_SMOKE=$smoke"
               --env "DEV9001_CHAIN_NINE=$nine" --env "DEV9001_CHAIN_BUSINESS_NINE=$combined")
        if [[ $business == 1 ]]; then
            scripts+=(business.py)
            # The structure library loads RDKit's 2D renderer. Only bind
            # the missing runtime libraries, never a display or X socket.
            for lib in libXrender.so.1 libX11.so.6 libXext.so.6 libxcb.so.1 libXau.so.6 libXdmcp.so.6; do
                path=/usr/lib/x86_64-linux-gnu/$lib
                source=$(realpath -e "$path")
                [[ -f "$source" && "$source" == /usr/lib/x86_64-linux-gnu/* ]]
                args+=(--mount "type=bind,src=$source,dst=$path,readonly")
            done
        fi
        if [[ $nine == 1 ]]; then
            scripts+=(nine.py nine_audit.py)
            joint=${DEV9001_CHAIN_JOINT:-0}
            extra=${DEV9001_CHAIN_EXTRA:-0}
            [[ "$joint$extra" =~ ^(00|[123][01])$ ]]
            continuous=${DEV9001_CHAIN_CONTINUOUS:-0}
            [[ $combined == 0 || "$joint$extra$continuous" == 000 ]]
            [[ $continuous == 0 || ( $continuous == 1 && $joint$extra =~ ^[23]1$ ) ]]
            if [[ $joint != 0 ]]; then
                args+=(--env "DEV9001_CHAIN_CONTINUOUS=$continuous")
                scripts+=(joint_audit.py)
                args+=(--env "DEV9001_CHAIN_JOINT=$joint" --env "DEV9001_CHAIN_EXTRA=$extra")
            fi
        fi
    fi
fi
for script in "${scripts[@]}"; do
    install -m 0400 "$repo/scripts/ci/dev9001_chain/$script" "$snapshot/$script"
done
args+=(--mount "type=bind,src=$snapshot,dst=/repo/scripts/ci/dev9001_chain,readonly")
if [[ ${DEV9001_CHAIN_TG:-0} == 1 ]]; then
    model='rf_Glass transition temperature_exp.pkl'
    policy=config/examples/entitlements-example-v1.json
    for file in "model/$model" "$policy"; do
        [[ -f "$file" && "$(realpath -e "$file")" == "$repo/$file" ]]
    done
    [[ "$(sha256sum "model/$model")" == "f8a207538832b1d1ecdf80cc380194dcf8f92d13d2381042022170c217559df2  model/$model" ]]
    [[ "$(sha256sum "$policy")" == "241c0e8471b1788a73d385170978fcc76021cc74820b22e46bcd45610a23304d  $policy" ]]
    if [[ ${nine:-0} == 1 ]]; then
        # Only the nine pinned names. Host verifies the list. Guest checks every model before loading.
        fixture=scripts/tests/fixtures/station-rf-reference.json
        [[ "$(sha256sum "$fixture")" == "97f927f1aa4c59faa758c9080fde40c5c38da06f2f72667044c1af6f915291df  $fixture" ]]
        mapfile -t files < <(python -c 'import json,sys; print(*json.load(open(sys.argv[1]))["weights_sha256"], sep="\n")' "$fixture")
        [[ ${#files[@]} == 9 ]]
        for file in "${files[@]}"; do
            [[ "$file" == "$model" ]] && continue
            [[ -f "model/$file" && "$(realpath -e "model/$file")" == "$repo/model/$file" ]]
            args+=(--mount "type=bind,src=$repo/model/$file,dst=/tg-model/$file,readonly")
        done
    fi
    args+=(--env DEV9001_CHAIN_TG=1
           --mount "type=bind,src=$repo/model/$model,dst=/tg-model/$model,readonly"
           --mount "type=bind,src=$repo/$policy,dst=/tg-policy.json,readonly")
fi
exec docker --host unix:///var/run/docker.sock run "${args[@]}" --entrypoint /bin/bash "$pg" \
    /repo/scripts/ci/dev9001_chain/bootstrap.sh
