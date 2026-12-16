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

## 本机完整平台部署

完整站使用上文同一套二十一户登记、卷、授权数据库和 TLS 证书。门户监听 `https://app.capacity20-m6.test:19260`，隔离工作区监听 `https://agent.capacity20-m6.test:19261`，两个名称均指向本机 `127.0.0.1`。浏览器入口和接口测试都应使用这两个证书名称。

启动参数 `--platform-dir /data/lzq/nexpoly-m6-twenty-local-20261209/platform` 将生产构建的 NexPoly SPA、完整业务 API 和逐次复核权益的原生工作区放到同一门户。该目录归站点操作员所有，模式为 `0700`。持久路径的约定如下。

| 相对路径 | 用途 |
| --- | --- |
| `www/index.html` 和 `www/assets/` | 同一隔离提交的门户生产构建和 Ketcher 静态资源 |
| `pg/.s.PGSQL.5432` | 本站 PostgreSQL Unix socket，完整 API 只读挂载目录到 `/m2pg` |
| `ipc/server.sock` | 完整业务 API 的受限 Unix socket，由完整 API 创建 |

Nginx 将 `/api/v1/auth/` 和 `POST /api/v1/openscience/workspace-ticket` 转到本站授权服务。其余 `/api/` 和 `/health` 转到完整 API。`/internal` 和 `/internal/` 在门户返回 404。两个服务使用相同数据库与登录 cookie。普通业务的权限检查继续由各模块执行。工作区票据和路由仍沿用逐次权益复核。

重建门户时使用整份隔离分支源码和锁文件安装的 Node 依赖（构建还读入仓库顶层 `polymer_md/` 和 `backend/tests/fixtures/`）。在该源码的 `frontend/` 中运行以下命令。将输出 `dist/` 作为完整的一次发布保存为 `www/`。在新目录构建可避免静态文件写入中断正在运行的站点。

```bash
VITE_OPENSCIENCE_PER_USER=true VITE_OPENSCIENCE_REUSE_FRAME=true \
VITE_OPENSCIENCE_LOGIN_PRELOAD_TRIAL=true VITE_OPENSCIENCE_WAIT_AT_LOGIN=true OPENSCIENCE_M6_LOCAL_FONTS=1 \
VITE_OPENSCIENCE_ROUTER_URL=https://agent.capacity20-m6.test:19261/ \
VITE_API_BASE_URL=/api/v1 VITE_SERVER_MONITORING_ENABLED=false \
npm run build -- --mode m2
```

开启 `VITE_OPENSCIENCE_WAIT_AT_LOGIN` 后，新登录且有助手权益的会员会看到“正在准备智能助手”。工作区在自己已获授权的页面内核对编辑器和会话列表后，带当前页面与本次随机挑战值通知门户；门户才显示已登录账号。打开和返回工作区仍会重新复核授权。用户可选择先使用其他模块，准备失败时可在助手页重试。普通会员的登录边界验收使用真实点击与键盘输入。以下命令以二十个独立浏览器上下文同步提交登录，每户一看到自己的账号便点击助手：

```bash
node scripts/ci/verify_openscience_login_completion.mjs --state "$station/site" --users 20 \
  --output "$out/login-boundary-20.json"
```

本机完整站使用 `--m3-adapters --m4`、已钉扎的网关镜像和已校验的 Qwen2.5-7B 本地权重。12 月 9 日的对照配置给本地模型 4 CPU 和 22 GiB。模型没有外部网络和 GPU 设备。另有独立的 PolyTAO 和逆合成适配器。既有 A/B 和旧二十户验收记录使用的 DeepSeek 模型路径见上文的原验收命令。

12 月 10 日的队列配置在同一 NUMA 节点选择 16 个不同物理核，把 CPU 编号以逗号分隔传给主管的 `--m4-local-cpus` 或 `OPENSCIENCE_M4_LOCAL_CPUS`。本站完整业务 API 和批处理使用 48–63 及其 SMT 兄弟 112–127，选择模型核时要避开这两组。主管将最终 CPU 编号、节点、并发推理数和账号容量写入 `site/running.json` 的 `local_model_queue`。每次模型出队仍核对账号授权、工作区代际和请求有效期。本站另设 `OPENSCIENCE_M4_PUBLIC_PREFIX=1`（也可传 `--m4-public-prefix`），在 worker 启动时计算公开研究模板前缀。单独开启队列时默认沿用原一次性计算。模型按每户实际完整输入和输出计量。

完整业务 API 的 RF 队列运行在一个 ASGI 进程内。在本站 `station_platform.py` 生成的 API 环境中设置 `RF_PREDICTION_QUEUE_CAPACITY=18`、`RF_PREDICTION_QUEUE_TIMEOUT_SECONDS=30` 和 `RF_PREDICTION_NUMERIC_PROCESSES=2`。两个常驻数值进程分别预装发布权重，各使用一个数值线程。原 ASGI 进程负责按户队列、授权和逐项计量。两个执行位配十八个等候位，每户最多有一个待执行或执行中的请求。多个 ASGI 进程会分别创建队列，改变全站总容量。重启恢复后可从门户查看本户的等待位置、取消仍在排队的请求，并通过原预测请求取得计算结果。

本机已将以下用户级服务装在 `~/.config/systemd/user/` 中，登录用户启用 linger。持久门户单元属于 `default.target`，依赖原配额 VM/存储中继和水位接收器。部署当天的门户与接收器由同名的活动临时单元接管，持久单元供下一次启动使用。活动记录位于 `$station/current-live/`。

```bash
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
systemctl --user status nexpoly-capacity20-site-dec09.service nexpoly-capacity20-oncall-dec09.service
station="$HOME/.local/state/nexpoly-m6-twenty-local-20261209"
curl --fail --silent --show-error --noproxy '*' --cacert "$station/site/tls.crt" \
  --resolve app.capacity20-m6.test:19260:127.0.0.1 https://app.capacity20-m6.test:19260/health
```

门户重启后，`nexpoly-capacity20-storage-dec09.service` 的辅助脚本使用原 SSH 配置核验已有 VM，必要时从原介质恢复。门户的启动后检查会重新采样三十二 GiB 阻写、三十六 GiB 恢复阈值。本站配置 `TimeoutStopSec=15min` 给 20 个驻留工作区逐个保存并回收实例。应用重启后先核对业务 API、门户和工作区主管的状态，再确认 20 户预热完成。

科研数据、业务 API 及计算服务使用数据盘上的站点配置。使用已有持久卷恢复时，先启动上述隔离站，再在以下目录依次恢复已发布的科研表和配套服务。本机操作手册 `platform-operations.md` 记录了镜像、资产版本、独立挂载和每个服务的健康检查。

```bash
cd /data/lzq/nexpoly-m6-twenty-local-20261209/platform
python3 station_platform.py restore
python3 enable_pmd.py
bash start_analysis.sh
python3 enable_literature.py
python3 station_platform.py start
```
