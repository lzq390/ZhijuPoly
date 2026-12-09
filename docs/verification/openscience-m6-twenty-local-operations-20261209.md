# 本机二十户隔离候选的容量和复跑方法

本机候选 `nexpoly-m6-twenty-local-20261209` 使用独立的 PostgreSQL、授权服务、存储虚拟机和二十一套身份。A–T 可同时驻留，U 用于检查满载后的拒绝行为。二十户交互站空闲 30 分钟回收，十户冷启动验收仍保留 90 秒回收窗口。每个工作区的后端内存上限是 768 MiB，配套容器 96 MiB。二十户准入核算 17,280 MiB，连同宿主机和已有 A/B 两户的余量，启动前需要 37,952 MiB 可用内存。真实模型、GPU 和科学作业需要另做容量核算。

| 媒介 | 已有站运行门槛 | 首次建站门槛（源卷和恢复卷均放数据盘） |
| --- | ---: | ---: |
| Docker 所在的系统盘，同时存放独立归档 | 76 GiB | 80 GiB |
| `/data` 工作区数据盘 | 76 GiB | 178 GiB |

主盘有二十一个源卷和二十一个恢复卷，每个卷启用 2,000,000,000 字节用户硬配额。逻辑容量 64 GiB 的稀疏归档盘位于另一块物理 NVMe。首次建站时已核对每个账号的配额、异户读取拒绝和原属主恢复。已有站复跑保留注册表、原卷、恢复卷及 PostgreSQL 持久卷。

## 启动已有站点

在本仓库根目录、同一 Bash 会话运行。使用准备该站的本地开发账号，前端已按锁文件安装依赖。先检查资源，再用已经钉扎的原介质启动。

```bash
set -euo pipefail
umask 077
station="$HOME/.local/state/nexpoly-m6-twenty-local-20261209"
vm="/data/lzq/${station##*/}/vm"
out=$(mktemp -d "$station/evidence/run-XXXXXX")
test ! -e "$station/site/running.json"
python3 -B scripts/ci/verify_openscience_m6_ten_capacity.py preflight --active 20 --runtime-only \
  --storage-parent "$vm" --backup-parent "$station/archive/disks" >"$out/preflight.json"
python3 -B scripts/ci/start_openscience_m5_web_vm.py --work "$vm" --resume >"$out/guest-start.json"
for attempt in {1..120}; do
  if ssh -F "$vm/ssh.conf" -o ConnectTimeout=2 m5-quota-guest 'test -f /run/m5-storage-ready' </dev/null 2>/dev/null; then break; fi
  sleep 3
done
ssh -F "$vm/ssh.conf" m5-quota-guest 'test -f /run/m5-storage-ready'
python3 -B scripts/openscience_m5_native_storage.py --vm "$vm" start >"$out/relay.json"
```

## 首次创建另一套空站

新站使用一个尚未占用的 ASCII 名称。本段创建并检查全部 21 套原卷与恢复卷。完成后可直接启动网页和主管。

```bash
set -euo pipefail
umask 077
name=nexpoly-m6-twenty-fresh-01
station="$HOME/.local/state/$name"
vm="/data/lzq/$name/vm"
archive="$station/archive/disks"
probe=(python3 -B scripts/ci/verify_openscience_m6_ten_capacity.py)
"${probe[@]}" preflight --active 20 --storage-parent /data/lzq --backup-parent "$HOME/.local/state"
"${probe[@]}" prepare --active 20 --station "$name"
mkdir -p "${vm%/*}" "$station/archive" "$station/evidence"
out=$(mktemp -d "$station/evidence/run-XXXXXX")
python3 -B scripts/ci/start_openscience_m5_web_vm.py --work "$vm" --owners "$station/owners.json" \
  --backup-dir "$archive" --local-destinations >"$out/guest-start.json"
for attempt in {1..180}; do
  if ssh -F "$vm/ssh.conf" -o ConnectTimeout=2 m5-quota-guest 'test -f /var/lib/nexpoly-candidate-storage.json' </dev/null 2>/dev/null; then break; fi
  sleep 3
done
python3 -B scripts/ci/openscience_m6_candidate_storage.py --vm "$vm" --output "$out/storage.json" \
  connect --packages-dir /data/lzq/nexpoly-m6-current-host-01/debs
jq -e '.status == "passed" and (.accounts | keys == ("abcdefghijklmnopqrstu" | split("")))' "$out/storage.json"
python3 -B scripts/openscience_per_user_dev.py --state-dir "$station/ws" register-quota-nfs \
  --manifest "$vm/native/manifest.json" --phase src --bindings "$vm/native/src-bindings.json" --readiness-seconds 120
```

## 启动网页并登记水位

新站和已有站都沿用上文的 `station`、`vm` 和 `out`。主管运行后可在同一进程内完成首次水位登记和预热。

```bash
sock="/run/user/$(id -u)/${station##*/}-oncall.sock"
export PATH="$HOME/.nvm/versions/node/v22.23.2/bin:$PATH"
export NODE_PATH="$PWD/frontend/node_modules"
export OPENSCIENCE_M6_TEN_AUTH_MODE=batch-reuse OPENSCIENCE_M6_TEN_PROBE_CHANNEL=1
gateway=$(jq -er '.gateway_image' "$HOME/.local/state/nexpoly-m6-deploy-01/site/running.json")
python3 -B scripts/openscience_m2_dev.py --environment deploy-m6 --capacity-twenty \
  --state-dir "$station/site" --registry "$station/ws" --candidate-members "$station/members.json" \
  --m3-gateway-image "$gateway" --m4 \
  --m4-deepseek-config /data/lzq/gith/nexpoly-dev/.runtime/openscience-mcp-dev/openscience.json \
  >"$out/site.log" 2>&1 &
site_pid=$!
for attempt in {1..240}; do
  kill -0 "$site_pid"
  if test -e "$station/site/running.json"; then break; fi
  sleep 2
done
jq -e '.capacity_twenty and .parent == "https://app.capacity20-m6.test:19260"' "$station/site/running.json"
fs=$(findmnt -n -o UUID --target "$vm")
mgr=(python3 -B scripts/openscience_per_user_dev.py --state-dir "$station/ws")
water=(set-disk-watermark --filesystem-uuid "$fs" --low-mib 32768 --recover-mib 36864)
if jq -e '.format == 4' "$station/ws/registry.json" >/dev/null; then
  "${mgr[@]}" "${water[@]}" >"$out/first-watermark.json"
fi
mkdir -p "$station/oncall"
python3 -B ops/openscience-per-user-dev/oncall_receiver.py --root "$station" --socket "$sock" init >"$out/oncall-init.json"
test ! -e "$sock"
systemd-socket-activate --listen="$sock" python3 -B ops/openscience-per-user-dev/oncall_receiver.py \
  --root "$station" --socket "$sock" serve >"$out/oncall.log" 2>&1 &
oncall_pid=$!
for attempt in {1..50}; do
  if test -S "$sock"; then break; fi
  kill -0 "$oncall_pid"
  sleep 0.1
done
test -S "$sock"
"${mgr[@]}" "${water[@]}" --alert-socket "$sock" >"$out/water.json"
jq -e '.state == "normal" and .write_allowed and (.workspaces|length) == 21' "$out/water.json"
```

运行以下入口，会用两个准备线程预热二十户，开启限时名册，执行单户与二十户交替浏览器测试，随后释放预热驻留并关闭名册。输出目录由脚本创建。另行准备一组混合负载时，可独立运行 `python3 -B scripts/openscience_prewarm_ten.py --active 20 --state "$station/site" --parallel 2 --hold-seconds 900`。

```bash
run_dir=$(mktemp -d "/data/lzq/${station##*/}/measurement-XXXXXX")
python3 -B scripts/ci/verify_openscience_twenty_interactive.py --state "$station/site" \
  --storage-parent "$vm" --output-dir "$run_dir/browser"
```

## 关闭本轮站点

浏览器测试完成、验收开关关闭后，在启动时使用的同一会话释放预热驻留。站点退出时会回收本次隔离容器。存储中继会检查所有源卷及恢复卷均已脱离容器后再退出。

```bash
python3 -B scripts/openscience_prewarm_ten.py --active 20 --state "$station/site" --release --parallel 2
kill -TERM "$site_pid"
wait "$site_pid" || true
test ! -e "$station/site/running.json"
python3 -B scripts/openscience_m5_native_storage.py --vm "$vm" stop
ssh -F "$vm/ssh.conf" m5-quota-guest 'sync && systemctl poweroff' || test "$?" = 255
kill -TERM "$oncall_pid"
wait "$oncall_pid" || true
if test -S "$sock"; then rm "$sock"; fi
```

重新开站继续使用 `--resume`。同一归档和工作区的磁盘身份及 inode 均受核验。
