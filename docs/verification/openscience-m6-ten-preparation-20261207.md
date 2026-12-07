# M6 十户独立候选准备与冷测

截至 2026-12-07，已在 `~/.local/state/nexpoly-m6-ten-prep-20261207` 生成 A–K 十一组独立账号、工作区标识、UID/GID 和空注册表。模板固定在 `8ba48a6932ec`。真实十户验收尚未开始。以下建卷、起站和冷测命令供五户冷启动验收通过且现场容量达标后执行，仅面向这个独立候选。部署 A/B 已计入预留。

## 冻结版本与容量闸门

在同一个 Bash 会话中复用已准备的 `owners.json`、`members.json`、`ws/registry.json` 和固定版本的代码目录。另建站点时才使用 `prepare --station 新名称`。此版本已核对 561 个前端依赖的版本及完整性标识，并实测 Node 22.23.2、Vite 7.3.6、Playwright 1.63.0 和 Chromium 153.0.8010.12。

```bash
set -euo pipefail
umask 077
station="$HOME/.local/state/nexpoly-m6-ten-prep-20261207"
target=/data/lzq
rev=8ba48a6932ecdd12104eb9dc88d8bdf49796ea3b
tree="$target/${station##*/}/runtime/$rev"
cd "$tree"
export PATH="$HOME/.nvm/versions/node/v22.23.2/bin:$PATH"
export NODE_PATH="$tree/frontend/node_modules"
test -f frontend/node_modules/vite/bin/vite.js
node -e 'const {chromium}=require("playwright"); require("fs").accessSync(chromium.executablePath())'
probe=(python3 -B scripts/ci/verify_openscience_m6_ten_capacity.py)
media=(--storage-parent "$target" --backup-parent "$station" --layout local-destinations)
"${probe[@]}" preflight "${media[@]}"
```

| 用途 | 主盘可用 | 独立备份盘可用 | 口径 |
| --- | ---: | ---: | --- |
| 建站，`local-destinations` | 118 GiB | 48 GiB | 主盘放 11 个源卷和 11 个恢复卷，备份盘放 32 GiB 归档盘 |
| 建站，`split` | 85 GiB | 81 GiB | 11 个恢复卷随归档盘放到备份盘 |
| 两种布局运行时 | 56 GiB | 按轮记录 | Docker 数据盘和已绑定源卷所在盘分别达到 56 GiB，MemAvailable 至少 42,112 MiB |

建站还要满足运行门槛及两块物理介质独立。十户实例预算为 21,440 MiB，共享宿主机内存保留 20,672 MiB，卷盘保留 36,864 MiB。预检返回 `2` 时查看 `blockers`，释放余量后重查。[容量预检与冷测入口](../../scripts/ci/verify_openscience_m6_ten_capacity.py)

## 新卷、站点与水位

以下命令采用 `local-destinations`。选 `split` 时，更改上面的 `--layout`，建盘命令同时省去 `--local-destinations`。`--restore-target` 用于跨宿主导入已有备份，另有恢复流程。首次建盘会在新卷内完成硬配额、恢复与属主核对。

```bash
vmroot="$target/${station##*/}"
vm="$vmroot/vm"
archive="$station/archive/disks"
ev="$station/evidence"
mkdir -p "$vmroot" "$station/archive" "$ev"
python3 -B scripts/ci/start_openscience_m5_web_vm.py --work "$vm" \
  --owners "$station/owners.json" --backup-dir "$archive" --local-destinations
```

新 guest 完成初始化后，第一条 SSH 命令返回成功。随后接入 NFS、核对十一户报告并登记源卷。每个属主有独立的 2,000,000,000 字节硬配额。已有原卷、跨机恢复卷均不参与登记。

```bash
ssh -F "$vm/ssh.conf" m5-quota-guest 'test -f /run/m5-storage-ready && test -f /var/lib/nexpoly-candidate-storage.json'
python3 -B scripts/ci/openscience_m6_candidate_storage.py --vm "$vm" \
  --output "$ev/guest-storage.json" connect --packages-dir /data/lzq/nexpoly-m6-current-host-01/debs
jq -e '.status == "passed" and (.accounts | keys == ("abcdefghijk" | split("")))' "$ev/guest-storage.json"
mgr=(python3 -B scripts/openscience_per_user_dev.py --state-dir "$station/ws")
"${mgr[@]}" register-quota-nfs --manifest "$vm/native/manifest.json" --phase src \
  --bindings "$vm/native/src-bindings.json" --readiness-seconds 120
deployment="$HOME/.local/state/nexpoly-m6-deploy-01/site/running.json"
gateway=$(jq -er '.gateway_image' "$deployment")
provider=/data/lzq/gith/nexpoly-dev/.runtime/openscience-mcp-dev/openscience.json
python3 -B scripts/openscience_m2_dev.py --environment deploy-m6 --capacity-ten \
  --state-dir "$station/site" --registry "$station/ws" --candidate-members "$station/members.json" \
  --m3-gateway-image "$gateway" --m4 --m4-deepseek-config "$provider" >"$ev/ten-launch.log" 2>&1 &
```

等候新站 `site/running.json`。确认 `capacity_ten` 为真、模型为 `deepseek-v4-flash-agent`，网关镜像和模型路由摘要与部署候选一致。站点使用独立 PG、证书和浏览器来源，端口为 19160–19163。总开关初始关闭。宿主水位注册需要新站 supervisor 在线，先登记目标盘，再初始化并绑定此站专属的回执库。

```bash
jq -e --slurpfile deployed "$deployment" '
  .capacity_ten and .model_id == "deepseek-v4-flash-agent" and
  .gateway_image == $deployed[0].gateway_image and .model_route_sha256 == $deployed[0].model_route_sha256 and
  .deployment != $deployed[0].deployment and .pg != $deployed[0].pg' "$station/site/running.json"
fs=$(findmnt -n -o UUID --target "$vm")
water=(set-disk-watermark --filesystem-uuid "$fs" --low-mib 32768 --recover-mib 36864)
"${mgr[@]}" "${water[@]}"
mkdir -p "$station/oncall"
sock="/run/user/$(id -u)/${station##*/}-oncall.sock"
recv=(python3 -B ops/openscience-per-user-dev/oncall_receiver.py --root "$station" --socket "$sock")
"${recv[@]}" init
systemd-socket-activate --listen="$sock" "${recv[@]}" serve >"$ev/ten-oncall.log" 2>&1 &
```

待 `test -S "$sock"` 成功后执行以下命令。检查报告列出 A–K 全部十一户且各自硬配额正确。`latest` 可查看候选接收端，`query 事件ID` 可核对单个回执。[宿主磁盘监控](../../ops/openscience-per-user-dev/candidate_water.py) · [值班回执端](../../ops/openscience-per-user-dev/oncall_receiver.py)

```bash
"${mgr[@]}" "${water[@]}" --alert-socket "$sock" >"$ev/ten-water.json"
jq -e '.state == "normal" and .write_allowed and
       (.workspaces | keys == ("abcdefghijk" | split(""))) and
       all(.workspaces[]; .user_hard_bytes == 2000000000)' "$ev/ten-water.json"
"${recv[@]}" latest
```

## 两轮真实网页冷测

每轮要求实例已全部回收，入口会重查运行门槛和浏览器依赖，再临时开启十户候选。A–J 同时从网页登录，以各自收到票据到健康就绪计时，K 到满载站点应收到容量拒绝。在线十户在各自工作区并发写入同名私有文件并回读。每轮保留独立的浏览器和资源报告，退出时关闭总开关并等待空闲回收。

```bash
out=$(mktemp -d "$ev/ten-cold-XXXXXX")
for round in 1 2; do
  "${probe[@]}" cold "${media[@]}" --state "$station/site" --round "$round" --output-dir "$out"
done
```

逐轮核对 10 户全部就绪、每户 ≤30 秒（10 个样本的最近秩 P95 为最大值）、K 被拒、十户文件写读成功、剩余实例为零、无 OOM。专站 PostgreSQL 中模型请求、工具操作、用量操作和结算行数前后须一致。此步骤验证冷启动、过载和零新增计费，十户真实预测和逐户结算需另行验收。[浏览器检查](../../scripts/ci/verify_openscience_m4_tools.mjs) · [用量核对](../../scripts/ci/openscience_m4_tools_ledger.py)
