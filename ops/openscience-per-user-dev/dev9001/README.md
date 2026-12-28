# 9001 隔离候选的本地检查

9001 原地址更新可选[不做 B0/B1 的直接更新](direct_update.md)。另见 [Lab 和停写权限](direct_roles.md)与[四个候选容器的离线复核](candidates.md)。

本目录提供离线校验和显式启用的组件。[9001 切换执行器](cutover.md)仅适用于已冻结的开发站 CPU 基线，默认只检查。默认的门户构建、旧站路由和监控启动参数保持原值，不能把它们直接用作 9001 隔离部署配置。

本地交接工具见[9001 更新和回退交接](release.md)、[紧急全闭](close_access.md)、[旧 API 适配](rollback.md)、[写入硬限额](disk.md)和 [M4 与 GPU1 清单](gpu.md)。

## 受控网络的 HTTP 开发模式

默认仍使用下文的双主机 HTTPS 和关闭入口。仅在 9001 受控开发网络中，可以另行选择固定地址 `http://114.214.255.154:9001`。浏览器无需修改 hosts、安装证书或放行其他端口。专属助手统一经过 `/assistant/`，没有域名跳转或回落到 9011。两种模式互斥，不能根据客户端头部自动降级。

HTTP 会明文传输登录信息、科研数据和会话。Host 与 Origin 校验无法限制网络来源。启用前要在网络侧限制访问范围并确认同 IP 上的服务可信。浏览器 Cookie 不按端口隔离。HTTP 使用独立的登录 Cookie、会话哈希域和限定助手路径的 HttpOnly 页面 Cookie。换协议后要重新登录。浏览器在 HTTP 下可能无法自动复制文本，仍可手动复制。

门户和助手共享浏览器源，只有经核验的助手应用可以在该源下执行。页面使用文档内临时存储，消息同时核验发送窗口、来源及挑战值。代理限制脚本路径并对助手 API 和用户文件设置禁止执行的沙箱及附件响应。每次核销须匹配签票的登录会话，后续请求还要同时匹配当前登录、页面标识及页面 Cookie。此方案依赖受信任的前端代码，无法提供双域名的浏览器隔离。

```bash
origin=http://114.214.255.154:9001
release="$(mktemp -d)/web"
python scripts/build_dev9001_web.py --http-dev --parent "$origin" --agent "$origin" --output "$release"
python ops/openscience-per-user-dev/dev9001/check_edge_nginx.py --http-dev
python ops/openscience-per-user-dev/dev9001/edge.py --http-dev --parent "$origin" --agent "$origin" --variant closed
```

上述命令仅供离线制品构建及核验。构建时需已提交的输入，校验时保留 `--http-dev` 和同一原点。完整链路见[临时验证环境](../../../scripts/ci/dev9001_chain/README.md)。

## 离线复现

从仓库根运行。需要 Python 3.11 及 backend/requirements-ci.lock、Node 22、frontend 中已安装的 Playwright 和 Chromium、完整 npm 离线缓存、Nginx、OpenSSL 和 Linux bubblewrap。回退包依赖旧工作台 Git 对象 `e06ca81ae088350a146e6eefbe98e4b750ab2880`。输出目录必须位于仓库外且尚不存在。下列 .test 域名仅用于测试。

```bash
python -m pytest scripts/tests/test_build_dev9001_web.py scripts/tests/test_dev9001_{scope,registry,water,release,cutover,disk,workspace,gpu}.py ops/openscience-per-user-dev/dev9001/
node --test ops/openscience-per-user-dev/dev9001/router.test.mjs
python ops/openscience-per-user-dev/dev9001/check_edge_nginx.py
python ops/openscience-per-user-dev/dev9001/check_edge_nginx.py --monitoring
release="$(mktemp -d)/web"
python scripts/build_dev9001_web.py --parent https://app.dev.test:9001 --agent https://agent.dev.test:9001 --output "$release"
node frontend/scripts/verify-dev9001-cache.mjs "$release"
```

复核时按构建命令补充 `--verify-sha256 "$EXPECTED_SHA256"`，使用独立记录的摘要。需要同一 Git HEAD。构建工具在固定旧源上替换三份工作台测试、助手停用文案和外部字体引用，并在临时目录应用[单体 MD 导航修复](../../../scripts/ci/dev9001_chain/legacy-md-navigation.patch)。构建前核对补丁和四份旧文件的 SHA-256，应用后逐份核对新摘要，将九份结果写入回退清单。复核只读取固定提交与清单，不向现场检出应用补丁。缓存检查会新建只有回环接口的网络命名空间，以临时证书连续切换 R、S、I、R、I、S、R，检查 14 次加载和 6 个旧标签页的首次延迟加载。三个包保留本批全部带摘要的静态资源，同名异内容会中止构建。入口 HTML 禁用缓存和条件命中。跨批次升级仍要单独保留旧资源并复测。浏览器六场景使用合成登录和助手响应。

在一次性 CI 环境运行 `scripts/ci/test_openscience_m2m3_authority.sh`。该作业需要自己独占 /m2pg，先完成 M2、M3，再新建 PG16 克隆库 nexpoly_dev9001_test。只在此库安装 0001 和 0002。0003 至 0009、0012 的 DDL 及独立环境约束在强制回滚事务中验证，0010、0011 应拒绝目标。应用登录与签票分别经 Uvicorn Unix 套接字，测试客户端模拟边缘转发。不要向开发库执行旧站初始化或复用旧站名单。

## 演练组件约定

- 默认 HTTPS 模式的三种入口均保留 `http://114.214.255.154:9001` 及已列出的页面书签。Nginx 在同一 TLS 监听上处理明文首跳，只允许该 Host 的页面 GET/HEAD，返回禁止缓存的 302，目标固定为门户 HTTPS 源。仅保留格式匹配的 MD、DFT 和单体聚合任务编号或模式，知识搜索书签仅进入知识页。拒绝未知参数、接口、授权头、升级和带正文的请求。跳转清除片段，浏览器需在新门户重新登录。访客进入模块时原门户会清除任务参数，登录后需重开任务书签。不要在明文首跳发送凭据。助手仍由门户内嵌，两个 HTTPS 名称需独立解析并通过证书验证。
- `edge.py` 只渲染配置，默认 closed。门户静态目录为 /srv/dev9001/www/{closed,isolated,rollback}，两域使用同一可信证书的不同 DNS 名。精确签票 POST 只在 isolated 转发，平台业务走 platform.sock，助手走 router.sock。监控参数默认关闭。原 Vite 的 MCP 代理尚无替代。
- 仅受信边缘和对应进程可访问 /run/dev9001。限制目录属主与组，禁止向工作区挂载该目录。Uvicorn 必须走专用 UDS 并关闭通用代理头信任。边缘覆盖 Host 相关转发头和客户地址。默认 HTTPS 下两个服务使用同一开发会话、专属 Secure Cookie nexpoly_dev_9001、仅门户的 ALLOWED_ORIGINS 和相同的 OPENSCIENCE_DEV9001_PARENT_ORIGIN、OPENSCIENCE_DEV9001_AGENT_ORIGIN。旧 HTTP 例外不能继承。
- 一次性演练中的独立票据服务使用 OPENSCIENCE_M2_ENVIRONMENT=dev-9001，设置独立 OPENSCIENCE_M2_ROUTER_TOKEN_FILE，禁止传 seed、管理 DSN、M3/M4 旧启动项。只处理签票、兑换、复核。登录提示不授予权限。监控需单独配置 dev9001.parent_origin 与 dev9001.agent_origin，原三人白名单保持有效，启用时必须传独立配置、--dev9001 和匹配的边缘 --monitoring。
- 默认 HTTPS 的路由配置仅接受 environment=dev-9001、enabled=true、public_origin、单一 parent_origins、quota_files=true、socket_dir、supervisor_socket、service_token_file、registry_json、ui_root 和 30 秒启动期限。目录由路由运行用户持有，权限 0700 或 0750。authority.sock 与 workspaces/supervisor.sock 必须先就绪。路由启动读取并固定 registry_json，交接时核对部署、用户、工作区、UID/GID、盘 UUID、运行代次和令牌摘要。令牌轮换后原页面必须重新授权。路由联合测试用替身返回运行实例及卷状态。

## 新站登记与冷恢复顺序

以下是离线验证的接口约定。现有开发服务、旧容量站和生产共享助手均不在操作范围内。

1. 在一次性 PG16 内，先用 `authority_db.install` 安装关闭的授权关系，再以约定顺序调用 `export_members(conn, owners)`。仅验证并导出已有绑定。双户为 A/B，扩容演练使用独立的 21 户登记，A–T 可获权，U 作为容量对照。任何绑定或总开关已打开时拒绝导出。真实库尚需独立迁移与审批。禁止复制测试用户或在原注册表上改名单。
2. 在私有目录用 `dev9001_registry.py` 的 `--members`、`--backing-uuid`、`--low-mib`、`--recover-mib`、`--output` 固化计划。两个输入身份文件均须是 0600、单链接、当前用户所有的绝对路径。主管 `init` 同时传 `--dev9001-plan` 和 `--candidate-members`。路由的 `registry_json` 只指向该计划，切勿传可变的 registry.json。双户指定 `--max-active 2`，21 户指定 `--max-active 20 --memory-profile interactive`。两者均以格式 6 开始，不接受实例请求。
3. 主管根目录为专属 0700 持久目录，在路由和主管的命名空间使用相同规范路径，例如 `/run/dev9001/workspaces` 上的独立挂载。不得用软链接或旧站套接字别名。边缘只获其所需套接字权限。数据盘必须是另一块已确认 UUID 的 ext4。每户另建 3 GiB 文件系统，用户硬限 2,000,000,000 字节。仅镜像逻辑容量即 6 或 63 GiB，还需预留恢复水位、元数据、快照、备份、Docker 和共机安全余量。随机分配的 UID/GID 在目标机上还需做冲突检查。
4. `candidate_direct_volumes.py` 仅接受全新介质目录。通过挂载与容量检查后独占写入 dev9001-source.json，再创建固定 UUID 的独立盘。中断时保留现场，严禁删掉占用记录自动重试。独立守护和看门狗必须先确认全部卷与配额。主管 `register-quota-direct` 进入格式 7 后仍需闭写。首次建盘、特权挂载和重挂均需在授权的独立影子机验证。
5. 先初始化 `oncall_receiver.py --dev9001-registry <主管根目录> init`，用专属 systemd 套接字向同参数的 `serve` 传入 `host-watermark/oncall.sock`，权限 0600。启动专属主管轮询后按计划配置水位和该告警地址。验证回执、磁盘异常闭写及恢复后再放行。冷重挂先停流并清空租约与实例，保留介质、计划与注册表，旧守护退出，替换守护保持全部组配额门关闭。显式 `--reattach` 核对持久身份并清除原水位放行，须重新配置及复核。
6. 基础模式下实例仅转发私有 Unix 通道，不启动示例模型，也拒绝继承旧 M3 配置。工作区模型与 Tg 工具由下述开发模式单独启用。平台结构工作台助手另需 Responses 通道。繁忙时只有服务端确认未派发且额度已释放，才提示用户重新提交，新提交需重新选择图片。未知结果仍复用原请求键。

### 已预留的 21 户介质

可在正式库扩展安装前完成离线存储预绑定。以已核验的新普通账号 UUID 生成只含身份的存储名册和计划。格式 6 的主管不能启动实例。后续安装开发扩展时，用同一份计划和 U 身份执行 `runtime_db.verify_closed`，确认总开关与全部 21 个授权均关闭。离线名册不能代替数据库核对。

仅当目标目录尚未创建且同级 `reserve` 仍是完整的 21 份空白预分配文件时使用下列一次性操作。先从独立记录取得计划和原始预留清单的文件摘要。

```bash
python -B ops/openscience-per-user-dev/candidate_direct_volumes.py prepare \
  --root /data/lzq/dev9001-output-workspaces/media --registry "$REGISTRY" \
  --plan "$PLAN" --plan-sha256 "$PLAN_SHA" --reservations-sha256 "$RESERVATIONS_SHA"
```

工具锁定原目录、主管和全部文件，核对设备、inode、FIEMAP 空白区间和物理分配，独占登记后在同一文件系统内原位改名并以 `nodiscard` 格式化，不新增第二批镜像。原始预留清单仅保留为来源凭据。中断时保留现状和占用记录。禁止重复格式化、退回普通建盘或清理未知文件。格式化创建配额元数据。实际 UID 硬限额要单独设置并核验。若已离线写入，守护首挂仍需核对同一限额，在初始化工作区后设置组配额闭写并由看门狗复核。

上线前仍要核实独立站点 DNS 与证书、可信镜像及冻结资产、开发库迁移与恢复、用户到卷和运行身份的映射、按户资源上限、原业务计量和受控真实任务。这里的登录及路由测试不能作为真实 20 户性能证据。

## 9001 专用后端与数据库

此模式为独立入口，默认关闭。常规平台镜像、开发 Compose 和共享助手启动命令不变。不要向普通的 `app.main:app` 进程传入专用模式开关。启动开发模式前，先在隔离副本确认专用域名、权重、策略、角色和服务挂载。任何运行命令都不安装扩展、不创建账户、不授权用户。

### 后端配置

从镜像的 `/app/backend` 工作目录使用 `python -m app.dev9001_runtime --check` 核对配置、私有文件、应用组装与九种性质模型文件是否存在。它不连数据库、不启用监听、不启动模型。此检查不验证证书、网络、权重内容、数据库和站点健康。获准运行时使用同一模块去掉 `--check`，单进程独占 `platform.sock` 和 `authority.sock`。拒绝覆盖占用或残留的同名文件。对端未就绪前保持入口关闭。不得使用多进程、热重载、通用代理头或裸 TCP 监听替代。

以下是这个后端进程单独需要的配置。固定参数由 `backend/app/dev9001_config.py` 的 `REQUIRED` 和 `validate_environment` 校验。该配置不适用于其他进程。

| 配置范围 | 专用值 |
| --- | --- |
| 开关和环境 | `NEXPOLY_DEV9001_RUNTIME=1`、`GPU_BROKER_ENVIRONMENT=dev`、`OPENSCIENCE_M2_ENVIRONMENT=dev-9001`、`WEB_CONCURRENCY=1`、`DEPLOYMENT_DRAIN_ENABLED=true` |
| 会话 | `AUTH_COOKIE_SECURE=true`、`AUTH_COOKIE_NAME=nexpoly_dev_9001`、`ALLOWED_ORIGINS` 仅等于下文的门户源。禁止生产 HTTP、临时登录和旧授权例外。登录检查上限 8，保留真实 IP 限速 |
| 数据库 | `AUTH_POSTGRES_DSN`、`APP_POSTGRES_DSN`、`APP_SERVICE_POSTGRES_DSN` 分别为专用登录身份。仅连接 `lab-postgres:5432/nexpoly_dev`，分别继承 nexpoly_auth、nexpoly_api、nexpoly_service。PI 复用应用 DSN，实验数据使用独立的 `LAB_DATA_POSTGRES_DSN`。禁止管理员、跨角色及服务重定向 |
| 连接池 | `NEXPOLY_DB_POOL_ENABLED=1`、`NEXPOLY_DB_POOL_TIMEOUT_SECONDS=3`、`NEXPOLY_DB_POOL_AUTH_MAX=8`、`NEXPOLY_DB_POOL_APP_MAX=24`、`NEXPOLY_DB_POOL_SERVICE_MAX=8`。认证 8、通用应用 22、Lab 2、服务 8。Lab 从应用预算 24 内划分，不另设上限。四池合计 40，其他进程和非池化任务须另算 |
| 权益与计量 | `USAGE_METERING_ENABLED=true`、`USAGE_ENTITLEMENTS_ENABLED=true`、`USAGE_ENTITLEMENTS_ALLOW_EXAMPLE=false`，`USAGE_ENTITLEMENTS_POLICY_FILE` 指向与 A–T 和 U 名册绑定的专用策略。通用版本不得用于 9001，文件与库中不可变版本的摘要须匹配。关闭支付。禁止照搬测试配额或模拟账本 |
| RF | `RF_PREDICTION_NUMERIC_PROCESSES=8`、`RF_PREDICTION_DISPATCH_LIMIT=8`、`RF_PREDICTION_QUEUE_CAPACITY=12`、`RF_PREDICTION_QUEUE_TIMEOUT_SECONDS=120`。以下同前缀参数均设为 1，分别为 `SPLIT`、`EARLY_HANDOFF`、`SINGLE_ROW`、`REUSE_IPC_POLYNOMIAL`、`TREE_KERNEL`、`PARALLEL_METERING`。模型目录与原平台数据源、性质筛选 CSV、分析快照均需就绪 |
| M4 | `M4_LOCAL_MODEL=qwen2.5-7b-instruct`、`M4_MODEL_SOCKET=/m4provider/model.sock`。密钥从下文规定的文件读取。不要继承单独票据服务的令牌路径、旧网关变量、模型工作进程参数或演练开关 |

常规平台与专用授权运行在同一事件循环。双方共用停写状态、权益仓库、计量、排队和数值池。只有平台负责完整后台任务与 RF 生命周期。私有授权只复用原生预测 POST，须先核对一次性委派。名册中 A 至 T 按当前绑定复核，撤权后禁止预测、按性质检索以及取回历史 RF 结果，保留本人计量凭证。U 禁止使用助手与 RF。未登记且无历史绑定的普通会员保持原平台预测权益，无专属助手权限。结构检索不进入 RF。网页离开与工具调用通道异常断开具有不同语义。仅在尚未运行时确认取消，已经执行的任务需等待结算。

### Lab 连接与回退

实验数据为原平台共享运维数据。普通会员和对照均无权通过门户访问，不能把独立数据库登录解释为向工作区开放接口。保留现有 Lab 登录和原授权供旧版回退，勿把表权限给通用应用或认证角色。仅在隔离恢复库上为专用服务新建独立登录，由受控凭据管理单独提供密码。四个身份应连接到同一数据库。

- Lab 登录为非特权、无角色成员关系、无对象所有权、无创建和转授权能力。仅允许 `lab` 的 USAGE、`lab.test_projects` 和 `lab.sample_measurements` 的 SELECT，以及测量表业务列的 INSERT。列集是 `sample_id, experiment_project, instrument_id, operator, collection_time, temperature, concentration, result_value, result_unit, remarks`。主键须由 identity 分配，禁止显式写 id 或授予序列权限。
- 保持 PI、认证、服务与 Lab 连接分离规则。后台服务按 0018 迁移保留 Lab 两表只读权限。专用 Lab 登录使用 `NOINHERIT`，不得拥有库内对象、获得数据库或模式转授权，或执行可见的 Lab 和 public 模式下的 SECURITY DEFINER 函数。启动预检核对每个登录的数据库身份和实际权限。专用模式禁止复用旧 Lab 账户的整表 INSERT 或序列权限。检验事务回滚、重复值、越权拒绝及 Lab 池耗尽时的应用可用性。关闭专用模式后按旧版连接配置回退，核对已有实验记录仍可读。
- 认证、应用和服务登录均核对当前权限、PG16 可切换角色以及每个身份继承的权限。服务登录本身须能读取两表。所有可切换身份都不得突破所属登录的权限上限，包括执行 Lab 模式的 SECURITY DEFINER 例程或转授例程执行权。
- 客户端权限矩阵由门户中间件执行。集成检查要求会员 A 与对照 U 的六个 Lab 请求均被拒绝，且拒绝期间 Lab 池借用次数不增加。不得用跨户行级隔离的结论描述这两张共享表。

### 独立扩展与恢复

1. 从实际 21 个已完成首次登录设置、有效非系统用户生成并单独核验名册，以最后一项 U 作为拒绝对照。独立记录计划文件原始字节的摘要，核实数据卷、UID、目录和密钥。不可将临时库用户迁入。
2. 仅在经授权的维护窗口使用本地 Unix 维护连接。先验证备份能在独立副本恢复、关闭入口并停止所有写者。需要空闲的 psycopg 默认元组连接，目标为 PG16 开发库、完整标准 0026 账本和全空扩展命名空间。数据库名本身无法证明该库是副本，维护方须另验实例身份。
3. 执行 `runtime_db.install(conn, owners, control, control_login=login)`，再用相同参数调用 `runtime_db.verify_closed`。其中 `owners, control` 来自 `app.dev9001_config.read_roster(raw, digest)`，`control` 是 U 的 UUID。另一个参数 `login` 是[切换执行器](cutover.md)独立停写账号的 PostgreSQL 登录名。安装器逐一核验脚本摘要，在同一事务安装 M2、M3、M4 与名册约束并写入权限摘要。拒绝重复安装，不执行演练的 0013，不改标准账本。复核时检查目录摘要、账本、21 项绑定与全闭开关。U 由约束禁止启用。服务启动前读取四角色权限、强制行级隔离、撤权触发器及绑定。启动后还要验收真实登录、平台后台任务、数据库余量、委派、模型服务和入口，才可另行批准逐级放行。
4. 撤回时先关入口和总授权，确认旧票据、代次与委派失效，停止新任务并排空队列、计量和后台写者，核对结算与回执。确认退出后再移除专用进程、套接字挂载和环境配置。保留扩展和数据用于核对。旧版本须先通过同库兼容回退演练。有新写入时先保存切换点 B1，再做差异核对与恢复，禁止直接覆盖为 B0 或删除库表及用户卷。

**独立停写账号**

切换用的 `login` 应与 `control.json` 的 user 完全一致。该身份须预先具备库连接权限、`governance` 和 `polymerization_batch` 两个模式的 USAGE、`governance.deployment_control` 的 SELECT 和六列 UPDATE（`drain_enabled, activated_at, updated_at, activated_by, reason, release_sha`），以及 `polymerization_batch.worker_status` 三列 SELECT（`singleton, available, heartbeat_at`）。仅限独立非特权登录，不得加入其他角色、向其他角色授予该身份、拥有业务对象、转授权或持有额外业务表权限。安装器不会创建此账号或为它补发停写权限。

首次安装时，在冻结目录摘要前为该登录授予 `openscience_m2` 的 USAGE、`environments` 的 `environment, enabled` 两列 SELECT 和 `workspace_bindings` 的 `environment, enabled, is_control` 三列 SELECT。执行器据此检查全闭状态，无权读取名册标识、签票或修改开关。后续校验会复核同一身份及权限。未使用执行器的旧离线测试仍可省略 `control_login`，省略时安装器不添加开关读者。不要在安装后另授开关权限，权限变化会导致目录摘要失配。

**PG16 逻辑恢复后的权限复核**

在独立空库上恢复角色、所有权和数据后，先核实目标实例、归档摘要、名册及全闭状态，保持断流和停写，再执行 `runtime_db.verify_closed`。PG16 的 `pg_dump` 可能省略与默认值相同的显式权限。此时 `openscience_m2.dev9001_migrations` 原有的仅属主权限在恢复后会表示为 `relacl IS NULL`，严格目录校验仍会拒绝。

只有在与备份源的目录逐项比较确认仅此差异、表属主仍为维护用户时，才在离线恢复库显式调用一次 `runtime_db.restore_ledger_acl(conn, owners, control)`，再执行 `verify_closed`。该操作重放原有撤权语句，在同一事务复核全部目录、原账本及绑定，不改写摘要。实例归属与备份来源须独立验证。遇到额外授权、开关开启、其他差异或无法确认来源时，保持关闭并排查。启动和一般校验不会自动修复。

### 可重复的本地集成检查

从仓库根目录使用锁定后端依赖和 CI 固定摘要的本地 PostgreSQL 16 镜像。下列脚本仅创建断网临时容器和私有 Unix 套接字，不接收线上库参数。使用合成数据与测试策略，模型推理端提供固定测试响应。RF 计算使用仓库权重和真实 8 进程。此验证不能替代真实域名、GPU 或 20 户性能验收。

```sh
PYTHONPATH=backend:. python ops/openscience-per-user-dev/dev9001/verify_runtime_db_pg16.py
PYTHONPATH=backend:. python ops/openscience-per-user-dev/dev9001/verify_runtime_rf.py
```

## 9001 开发模式的助手进程与挂载

这份配置约定供核对开发环境使用。默认关闭，未启动服务，未安装数据库变更。启用前需完成独立镜像验收、存储登记、水位告警、开发数据库与密钥复核，并保持边缘关停和授权关闭，直到各组件通过检查。旧演练镜像含只允许测试域名的网关，无法直接复用。

主管、路由、M3 网关、M4 模型进程分别运行在仅有 `lo` 的网络命名空间，各自显式传入 `NEXPOLY_DEV9001_RUNTIME=1`。后端使用独立的开发数据库网络。按进程分配环境变量和挂载，禁止继承 `DEV9001_*` 演练、旧容量站、外部服务或种子配置。下列文件路径均为进程内绝对路径。共享的受控对象使用专用非 root UID 或一致的 UID 映射。只开放各进程需要的文件，工作区容器只能获得自己的工具通道、受控代码、挂载卷与运行凭据。

| 进程 | 必需条件 |
| --- | --- |
| 后端、主管、路由 | 各自只读同一 `/run/dev9001/plan.json` 的原始字节，`NEXPOLY_DEV9001_REGISTRY_SHA256` 使用独立确认的 64 位小写十六进制 SHA-256。21 户完整登记，A–T 可获权，U 仅供对照。 |
| 后端、路由、M3 网关 | `OPENSCIENCE_DEV9001_PARENT_ORIGIN` 与 `OPENSCIENCE_DEV9001_AGENT_ORIGIN` 分别是已核验的门户和助手 HTTPS 源。必须是两个不同的同级 DNS 名及端口 9001，不接受 `.test`、`.invalid`、`.localhost`。 |
| 主管 | 仅主管访问本地 Docker Unix 套接字，使用与 Docker 一致的 PID 视图核验常驻中继。持久目录 `/run/dev9001/workspaces` 为 0700。主管独占写入 `/run/dev9001/assistant/generations`，目录 0755，代次摘要文件 0444。后端将该目录只读挂为 `/m3generations`。 |
| 路由 | 冻结的助手 UI 只读挂为 `/srv/dev9001/assistant-ui`。路由启动时核验首页和主题预加载脚本摘要，在内存中为原版主题追加同版本的 `login-ready.js`。已追加的副本须逐字节一致，旧版或重复追加会导致启动失败。工作区注册目录和凭据只读。路由读取 `router.key`、`assistant/model.key`、`assistant/ingress.key`，创建 `router.sock` 及各户 `assistant/peers/<workspace>/tools.sock`。主管与 Docker 宿主的工作区、工具通道路径需相同。 |
| M3 网关 | 只读授权套接字及下述两把密钥，仅 `assistant/gateway` 可写。按 `ops/capability-gateway-per-user-dev/build_image.py` 离线构建并验证新镜像，固定镜像摘要。原生六工具目录校验保留，工作区仅获得单 Tg 工具，每轮限一笔，网关仅允许 `POST /api/v1/predict`。门户与助手使用后端同一 RF 队列，8 个计算位、12 个排队位。 |
| M4 模型进程 | 仅本地 Qwen2.5-7B-Instruct，单张已审核的 BF16 GPU。只读挂载已校验权重 `/model` 和公共提示文件 `/m4-public-research.txt`。独立 0700 目录 `/m4provider` 与 `/m4receipts`，后端仅获得模型套接字通道，路由的模型请求仍须经过授权。 |

`/run/dev9001` 由专用用户持有，权限 0700 或 0750。其下 `assistant`、`assistant/gateway` 和 `assistant/peers` 为 0700。计划与凭据文件为当前 UID 所有的单链接普通文件，权限 0600，禁止软链接。四把密钥各自独立，使用 32–256 个 URL 安全字符，可带一个换行。后端只读 `router.key`、`gateway.key` 和 `assistant/model.key`。轮换时先停止接流，依次更新受控挂载并重新启动相关进程。单独绑定的套接字文件在上游重启后必须重新挂载。

主管首次登记在格式 7、主管停止、无实例、无租约、无既有代次的条件下进行。按表中约定提前创建私有目录和空代次目录。使用 `scripts/openscience_per_user_dev.py --state-dir /run/dev9001/workspaces prepare-dev9001-assistant` 生成并登记只读覆盖层与 20 个工具通道目录。主管使用 `scripts/openscience_per_user_service.py --state-dir /run/dev9001/workspaces`。恢复时核对原登记、代码和介质，保留原代次并清理失效套接字，禁止重复初始化或套用另一套名册。

路由从 `ops/openscience-per-user-dev/m2-router.mjs --config <私有配置文件>` 读取下列 JSON。部署工具填入两个真实源，替换占位值。等待 `workspaces/supervisor.sock`、`authority.sock` 和网关套接字均就绪再启动路由。边缘仅使用 `platform.sock`、`router.sock` 以及精确签票入口，内网接口不得透传。

```json
{
  "environment": "dev-9001", "enabled": true, "quota_files": true,
  "assistant": true, "mixed_gate": true, "startup_timeout_seconds": 30,
  "public_origin": "<OPENSCIENCE_DEV9001_AGENT_ORIGIN>",
  "parent_origins": ["<OPENSCIENCE_DEV9001_PARENT_ORIGIN>"],
  "ui_root": "/srv/dev9001/assistant-ui",
  "socket_dir": "/run/dev9001",
  "registry_json": "/run/dev9001/plan.json",
  "service_token_file": "/run/dev9001/router.key",
  "supervisor_socket": "/run/dev9001/workspaces/supervisor.sock"
}
```

路由制品应包含 M3 适配器引用的共享 MCP 模块，即使只开放 Tg 工具也需要这些静态导入。停机先关闭入口和新授权，保留后端与网关接收取消请求。路由 CLI 处理 SIGTERM 或 SIGINT 后停止接收新连接，主 HTTP 连接最多排空 2 秒，随后终止剩余连接并释放所属工具监听。授权及结算有各自的超时，2 秒只适用于主连接。重启前核实主套接字与 20 个工具套接字已回收。异常退出时先查归属和监听进程，禁止按路径盲删。

M3 网关单独设置以下四项并使用上表的双域和运行开关。

```dotenv
OPENSCIENCE_M3_AUTH_SOCKET=/run/dev9001/authority.sock
OPENSCIENCE_M3_GATEWAY_SOCKET=/run/dev9001/assistant/gateway/gateway.sock
OPENSCIENCE_M3_INGRESS_KEY_FILE=/run/dev9001/assistant/ingress.key
OPENSCIENCE_M3_GATEWAY_KEY_FILE=/run/dev9001/gateway.key
```

M4 使用单进程 `uvicorn app.auth.openscience_m4_provider:create_app --factory --uds /m4provider/model.sock --no-access-log --no-proxy-headers`。在固定 GPU UUID 的隔离容器中单独设置以下各项及运行开关。只有后端配置 `M4_MODEL_SOCKET=/m4provider/model.sock`。保持原离线权重、设备和提示摘要校验，禁用知识服务及外部模型。

```dotenv
M4_LOCAL_MODEL=qwen2.5-7b-instruct
M4_LOCAL_MODEL_QUEUE=1
M4_LOCAL_BATCH_SIZE=2
M4_PUBLIC_RESEARCH_PREFIX=1
M4_MODEL_RECEIPTS=/m4receipts/receipts.sqlite
HF_HUB_OFFLINE=1
TRANSFORMERS_OFFLINE=1
CUDA_VISIBLE_DEVICES=0
```
