# 9001 关闭隔离功能时的切换与 L2 回退

本文下方的封存步骤、授权字段及 L3 独立恢复适用于默认流程。选择[直接更新](direct_update.md)时依照该文替换对应步骤，每一步授权都须额外绑定 `update_mode`，不提供数据库恢复。预建前参考[离线请求](candidates.md)及[独立登录](direct_roles.md)。

默认使用下文的 HTTPS 配置。另选[受控 HTTP 模式](release.md)时，全程保持同一种协议。回退桥使用 `--http-dev`，固定同一 IP 和 9001 端口，检查 HTTP Origin 及代理头，使用单独的 HTTP 登录 Cookie。无需 TLS 文件和挂载。入口检查只连接回环并指定原 Host，禁止跳转，验证门户内容、健康、内部路径、签票和 `/assistant/` 均符合关闭状态。旧 API 不识别新版会话域，回退后需要重新登录。两套方案均须执行停写和撤权。

`scripts/dev9001_cutover.py` 是有写入能力的执行器。默认只检查。仅适用已冻结的 9001 CPU 降级基线和相同的开发数据库。调用主体为原专用开发用户，使用完整、干净的候选源码和已锁定依赖的 Python 3.11。所有部署动作均须在另行授权的真实维护窗口内执行。

- 执行器能操作原 Vite、API、批处理 Worker 和四个预建候选容器。原 Vite 只能停止。9000 与 9011 只采集身份摘要。开发 PostgreSQL 容器只核对身份、地址及健康。数据库写操作仅经独立开发账号调整停写行。禁止置换原检出、按项目批量停启、重建旧容器或覆盖数据库。
- 仅切换 CPU 平台、唯一 Worker 和关闭入口的门户。全局开关与 21 个绑定都须关闭，包括 U。不会启动实例、签票入口、M3、M4 或任一 GPU 会话。在此状态下受授权保护的预测可能不可用。恢复平台写入不授予助手使用权。见 [M4 与 GPU1](gpu.md)。
- 宿主须已缓存[交接包](release.md)指定的镜像。构建和树恢复遵循[容量限制](disk.md)。宿主导入、解层、构建或恢复在执行器之外。HTTP 直接更新的镜像和预建操作均须先检查本批峰值，并在执行期间监控可用容量。程序不会创建账号、改授权、安装数据库、做备份或自行认定业务写入兼容。以上各项需独立完成或提供证据。

## 发布目录

选择仓库外的短绝对路径，规范路径，不得有链接。`D`、`inputs`、`tls`、`control`、`closed`、`rollback` 目录均属执行用户，权限 0700。私有文件均为 0600 单链接普通文件。不同发布使用不同目录，不能复制或编辑旧状态继续。不要在发布工具的进程环境中设置 PG 开头的变量。

| 路径 | 约定 |
| --- | --- |
| `package.json` | `dev9001_release.py stage` 的原始输出。第一次切换前会重新组装核对 |
| `web/`、`closed.conf`、`rollback.conf` | 通过清单核验的三套门户，及交接包中两个原始 Nginx 配置字符串，字节须一致 |
| `inputs/` | `plan.json`、`policy.json`、`router.key`、`gateway.key`、`assistant/model.key` 和 `worker.pgpass`。前三把服务密钥彼此不同，Worker 只使用其独立凭据和权益策略 |
| `closed/`、`rollback/` | 两个独立套接字目录。为嵌套只读挂载准备空的 `tls/` 目录及对应空挂载点。实际密钥和配置不放在这两个目录中。禁止预置任何套接字 |
| `control/` | 新 API 独用的管理套接字目录。不得挂给边缘或工作区 |
| `tls/`、`ca.pem` | 等待正式使用的两域证书链 `fullchain.pem`、私钥 `key.pem` 及单独的探测信任根。两域均用 9001。同一主机名不能兼任两个入口 |
| `control.json` | 仅含 user 和 password。仅连接 `127.0.0.1:15532/nexpoly_dev`，核对库 OID、数据库容器 IP 及内部端口。使用非超级用户，无建库建角色和绕过 RLS 的权限 |
| `inventory.json` | 独立冻结的清单。只通过外部可信渠道取得原文件 SHA-256 |
| `state.json` | 执行器自动原子更新。包括阶段、待完成动作、服务启动时间、停写状态、最后的内部计数、截止下界及历史摘要。保留原件 |
| `approval.json`、`deploy.json`、`L2.json` | 单次授权及独立交接回执。保护原件，按操作更新，不能用本次待执行的文件自签 |

控制角色只需要 governance 的使用权限、deployment_control 的 SELECT 和更新 drain_enabled、activated_at、updated_at、activated_by、reason、release_sha 六列的权限，能读取 Worker 心跳、锁状态及安装后的两个开关表。业务驱动启动前按[专用配置](README.md)独立核对四个数据库身份、权限和服务密钥。控制凭据不进入容器。API 与 Worker 均需连接同一个开发库。仅对预建并已审核的完整容器 ID 发放授权，尤其核实命令、健康检查内容、资源限制、网络别名、临时目录、只读挂载及各登录身份。

## 清单与预建目标

`inventory.json` 精确包含下表字段。单独核对真实资源，不能用测试值。

| 字段 | 含义 |
| --- | --- |
| `scope`、`dev_root` | `dev9001_scope.py --mode cpu verify` 输出中的 scope 对象和旧检出绝对路径 |
| `package_sha256`、`control_sha256`、`ca_sha256` | 对应文件的原始 SHA-256 |
| `actor`、`database_oid`、`worker_login` | 本次停写持有人、独立核对的开发库 OID 正整数、已核对的批处理服务登录名 |
| `protected` | 两个字符串键 9000 和 9011。每项为相应运行容器的 ID、镜像 ID、StartedAt、RestartCount 和状态用单空格拼接后的 SHA-256，无行末换行。`dev9001_host.protected()` 可供只读复核 |
| `api_mounts` | 容器目的路径到宿主绝对路径的映射。仅可选原站已冻结的业务数据和模型挂载，必须含 `/app/model`。权限与原站一致，排除 GPU 资源、代码和设备挂载 |
| `candidate_plan_sha256` | 仅 HTTP 直接更新必填。固定已复核的 `candidate-plan.json` 原始字节，启用旧站停写前复核容器身份、凭据与创建检查点 |
| `candidates` | `new-api`、`new-worker`、`closed`、`rollback` 四个键，各自为 Docker 返回的完整小写 64 位 ID，均未启动 |

候选统一命名为 `dev9001-<package_sha256 前12位>-<键>`，使用 `com.nexpoly.dev9001.package` 和 `com.nexpoly.dev9001.role` 标签记录完整包摘要及键。不得附加 Compose 项目。镜像分别取 backend、worker、edge、edge。由现有受控容器交付流程预建，不向正在运行的 Compose 项目加服务。执行器不接收任意命令、标签引用、远端 Docker 地址或自定义脚本。

- 统一使用执行用户的数字 UID:GID、runc、private IPC、只读根、去掉全部 capabilities、无设备、无特权、重启策略 no、日志驱动 none 和 `--tmpfs /tmp:rw,nosuid,nodev,size=256m,mode=1777`。绑定均为 rprivate。环境按 `dev9001_host.flags(role, package, inventory)` 逐项设置。镜像必须包含对应程序、Python 依赖和必要的离线资产。
- API 与 Worker 仅连接 `nexpoly_dev_default`，不发布端口。将原站 `.runtime/state/monomer-polymerization-batch` 读写绑定到 `/app/.runtime/monomer-polymerization-batch`。两者都明确启用批处理并指定此目录。禁止接管仍有写入者的存储。
- 预建 API 和 Worker 时用 `dev9001_host.flags` 的完整输出覆盖镜像默认值。两者沿用冻结的 CPU 业务开关，关闭 GPU Broker、单体 MD 和 DFT 提交，关闭生成模型、OCSR、逆合成和 PolyTao 并将四者设备指定为 CPU，保留 `GPU_PRELOAD_MODE=lazy`。新站使用 `NVIDIA_VISIBLE_DEVICES=void`、空的 `CUDA_VISIBLE_DEVICES` 和 `USAGE_ENTITLEMENTS_ENABLED=true`，保持计量开启，禁止示例策略。缺项或不匹配会阻止切换。
- API 运行 `python -m app.dev9001_runtime`。`closed/` 读写绑定至 `/run/dev9001`，`control/` 读写绑定至 `/run/dev9001-control`。inputs 下除 Worker 凭据以外的五份输入按相对路径逐个只读绑定至 `/run/dev9001`。健康检查应实际通过平台套接字请求 `/health`。启用独立维护套接字后，只有 `GET /internal/deployment/status` 可经该管理套接字读到同一进程的计数。它拒绝转发头与 TCP 请求。旧 API 仅由固定容器内回环探测读取状态。
- Worker 运行 `python -m app.monomer_polymerization_batch_worker`，同一命令附加 `--healthcheck` 作为健康检查。只读挂入 `/run/worker.pgpass` 和 `/run/policy.json`。健康检查在停写时可能直接成功，执行器还核对数据库 advisory lock 和宿主文件锁归属，恢复写入后要求新的可用心跳。
- 两个边缘均使用 bridge 网络，唯一发布 `0.0.0.0:9001` 至容器 TCP 9001。启动命令为 `nginx -c /etc/nginx/nginx.conf -g 'daemon off;'`。只读挂入对应套接字目录到 `/run/dev9001`、`tls/` 到 `/run/dev9001/tls`、`web/` 到 `/srv/dev9001/www`、对应配置到 `/etc/nginx/nginx.conf`。回退额外依赖[用户级临时适配器](rollback.md)，无需系统级服务。两种边缘均禁止签票、内部接口和助手域访问。

## 逐步执行

默认检查不切流、不执行迁移、不改停写行。它读取本地 Docker 和开发库，在私有运行目录串行加锁，并输出当前状态摘要、阶段及旧接口契约摘要。预检要求实际资源已就绪。

```bash
python -IB scripts/dev9001_cutover.py --directory "$D" --inventory-sha256 "$INVENTORY_PIN"
```

真实每一步都在上式附加 `--apply <动作> --approval-sha256 <独立授权文件摘要>`。`approval.json` 仅含 action、inventory_sha256、state_sha256、receipt_sha256 和 expires。state_sha256 绑定本次检查结果，采用 `dev9001_scope.digest` 的规范 JSON 摘要。expires 是有效期不超过 15 分钟的 Unix 秒整数。仅 deploy 与 L2 必须提供回执文件原始 SHA-256，其余步骤用 JSON null。摘要用于绑定已复核的输入，授权文件来源和执行窗口需由外部控制。

| 顺序 | 动作 | 停写与确认 |
| --- | --- | --- |
| 1 | `drain-old` | 检查原站、回退身份、发布包和四个预建容器。持久停写，记录精确拥有者、提交和时间 |
| 2 | `freeze-old` | 等待实际状态版本 5 的 13 类工作全零，仍有任务时拒绝。依次停原 Vite、Worker、API，检查锁释放。记录最后状态与 frozen_us |
| 3 | 独立封存 B0 | 停写期间完成各域和存量磁盘的统一快照，另行安装开发库所需变更，核对全部授权关闭。`deploy.json` 按[交接格式](release.md)制作，status 使用本次 state.json 留存的精确内部结果。截止点不得早于 frozen_us 或晚于当前时间 |
| 4 | `deploy` | 核对 B0、零在途回执及数据库开关。只启动新 API、Worker 和 closed。回环 TLS 校验证书、门户内容、API 健康、签票拒绝、内部路径拒绝和助手域拒绝。保持停写 |
| 5 | `resume-new` | 确认外部业务、备份和观察条件后单独批准。复核健康、授权和停写代次，事务中解除停写，确认真实新心跳 |
| 6 | `drain-new`、`freeze-new` | 独立授权两步，先停写并执行必要的 [L1](close_access.md)，再停新入口、Worker、API。新站仍在停写中可直接 freeze-new |
| 7 | 独立封存 B1 | 保留所有写后数据和增量。`L2.json` 须绑定原 B0、更晚 B1、兼容结论、适配器契约摘要和 CPU 降级确认。接线摘要只固定配置，不能替代真实接口验收 |
| 8 | `L2` | 原 API、唯一原 Worker 启动后，复核 21 户全部停用且无有效会话，再启动私有桥和回退门户。检查临时单元、进程命令、套接字对端、健康与 TLS。原 Vite 保持停止，不恢复或覆盖数据库 |
| 9 | `resume-old` | 独立批准后再次核对 21 户停用和会话撤销状态，恢复写入，要求新心跳。继续观察回退门户、登录、任务结算和数据差距 |

旧 API 不执行专用额度。回退前独立停用计划中 A–U 的 21 个普通账号并撤销会话，在旧站运行期间保持停用。执行器只检查，使用已固定的旧 API 容器内现有 `AUTH_POSTGRES_DSN` 只读核对认证角色、开发库 OID、PG 容器地址及端口。名册取自摘要匹配的计划，只经标准输入传入。控制角色不需要读取账号或会话表。任何账户缺失、仍启用、存在未撤销且未过期的会话或查询失败都会阻止继续。保留停写与现场，修正后用最新状态摘要重新批准同一步。复核是时点检查，维护期间仍应限制外部访问和并行账号变更。

注意维护期间已启动的门户可以响应读取。要求全程阻止公众访问时，维护窗口应另行保留外部流量限制，直至独立确认。每次启动期间仍须核对业务级健康、配置和容量。执行器不会将一次 HTTP 200 视为业务验收。

## 失败与断点

任何失败都先核对现场和 state.json。默认检查遇到 pending 时返回非零，列出待处理动作、状态摘要和当前停写标志。不要以命令失败推断写入已经关闭。数据库变更在提交前保存变更前后行。提交后确认失败时，使用新授权重试同一步，仅在原行或精确目标行时继续。Docker 超时后仅按相同 ID、预期单一变化及其他服务代次不变恢复，不使用强杀。候选 Worker 或边缘故障时，若新 API 仍可提供可信计数及原停写证明，可直接申请 freeze-new，仍需 B1 和兼容证明才能 L2。

无法确认工作归零、身份或事务归属，API 无可信状态，权限或数据不兼容时，保留维护和写后现场，转 L3 独立恢复。不得删除检查点、换 ID、恢复旧 Vite、把 B0 覆盖到有新写入的数据上或默认授权放流。

若恢复写入后 Worker 无心跳、入口异常，或 resume 的提交状态待确认，仍可独立授权新站 `drain-new` 或回退站 `drain-rollback`。需保留本次 state.json。执行器按原始事务行与当前数据库状态核对，锁定控制行后再次校验，拒绝接管其他轮次。入口及 Worker 可不健康或在同一次启动后已退出，API 必须健康且内部任务计数可信。重新停写不授予启动、切换或放流权限。新站退回维护后仍需按上述流程 freeze-new 和封存 B1。回退站重新停写后保留现场。
