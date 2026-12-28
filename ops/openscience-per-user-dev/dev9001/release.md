# 9001 更新和回退交接

本文的 B0/B1、备份容量及 L3 恢复要求适用于默认流程。已有 21 块专盘的 HTTP CPU 开发站可显式选择[直接更新](direct_update.md)，按该文交接，保留当前数据并仅支持兼容的应用回退。HTTPS 保持原流程。

这组工具分别处理原站身份、发布配置、停写证据、紧急撤权和受限写入。只适用于 9001。dev9001_release.py 只向标准输出写 JSON，不启动服务，不执行数据库迁移，不修改入口或解除停写。[切换执行器](cutover.md)与 L1 的数据库操作具有独立的写入效果。任何检查失败均不得据此恢复流量。

## 先固定范围

在受控主机使用锁定后端依赖的 Python 3.11 运行。所有摘要都从独立复核的记录取得。不要在执行时由待检查的文件临时生成信任值。设置 umask 077，输出到新建私有文件，避免跟随链接或覆盖原件。

```bash
python -IB scripts/dev9001_scope.py --dev-root "$DEV" --mode cpu snapshot
python -IB scripts/dev9001_scope.py --dev-root "$DEV" --mode cpu verify --expected-sha256 "$SCOPE"
python -IB scripts/dev9001_disk.py probe --data-bytes "$PEAK" --docker-bytes 0
```

默认模式为 gpu。cpu 只适用于原平台 GPU 已关闭的降级状态。两种格式不通用。原站冻结对象为 frontend-dev、backend、polymerization-batch-worker 三个完整容器 ID，lab-postgres 仅观察。不得按 Compose 项目标签整组处理。宿主签定的镜像、代码和所有原挂载需保留。只要重建或重启过容器，原摘要就需重新核对。检查不覆盖全部环境内容、密钥或持续变化的数据。

候选检出必须干净。旧检出允许一组严格限定的例外，须同时满足以下条件。

- CPU 模式，旧 API 和 Worker 的提交及文件树、工作台覆盖层与[固定版本](../../../scripts/dev9001_legacy_nav.py)一致。原镜像仍须与提交和文件树匹配。
- 仅有单体 MD 导航的四个未暂存修改，分别为旧门户下的 `App.tsx`、`routing.ts`、`App.monomerMd.test.tsx` 和 `App.researchTools.test.tsx`。每个文件的字节摘要必须与回退构建的修复结果完全一致。暂存、部分修复、其他变动、隐藏索引标志和链接均拒绝。
- 修复状态的 `legacy_navigation_sha256` 参与范围摘要。旧源干净时该字段不存在，两种状态不能相互替代。切换和恢复执行前均复核原文件，旧 Vite 停止后仍保留原检出及挂载。无需还原、提交或隐藏现场文件。GPU 模式仍要求干净检出。

默认按[磁盘工具](disk.md)核算 B0、B1、增量、恢复及临时空间的同时峰值。每个新增输出都需受约束。普通目录恢复和默认流程的构建、导入均需硬限额。直接更新仅对宿主镜像交付和预建改用逐批容量预检与监控。已缓存镜像可只读检查。零写入检查不能代替切换时的资源预算。

## 离线生成关闭配置

受控网络可选[HTTP 开发模式](README.md)。在 9001 专属发布票据中显式加入 `"http_dev": true`，`parent` 和 `agent` 均精确写为 `http://114.214.255.154:9001`，使用该模式的独立门户摘要。后端、网关和路由器使用 `OPENSCIENCE_DEV9001_HTTP=1`，路由器配置同时包含 `http_dev: true`。独立监控服务须在其 `dev9001` 配置内显式设置同名布尔值。切换清单 `ca_sha256` 必须为 `null`，无需挂载 TLS 目录。生成的关闭及回退入口不代理助手。恢复 HTTPS 时删除该票据字段并重新生成匹配的制品和清单。

HTTP 关闭版和回退版均无独立监控套接字，构建时关闭监控访问探测，服务器节点及 GPU 历史在此阶段不可用。隔离版仍保留监控接线能力，需要为其单独提供支持新会话的监控服务并启用对应边缘路由。禁止直接复用旧门户监控套接字。

HTTP 票据只向 9001 主管下发 `NEXPOLY_DEV9001_ADMISSION_PROBE=1`。主管需要同目录的 `dev9001_free_probe.py` 和已核验的本地检查镜像。并发启动共用临时只读空卷，每户在生命周期锁内核对部署、镜像、容器和卷，用本户身份重新测量可用空间。各户专盘、配额和磁盘水位检查独立执行。最后一户退出即删除临时容器及空卷。不要向服务配置写入 `NEXPOLY_DEV9001_ADMISSION_RECEIPT`。

若探针不可用，主管仍可判断现有实例和低水位清理请求，缺少容量读数时拒绝新增实例。发现同部署遗留探针或无法确认回收时，核对部署归属、容器和匿名卷的完整身份后再恢复。禁止按名称或标签批量清理。该功能不改变正式环境的主管配置。

默认 HTTPS 模式中，原 HTTP/IP 书签共用 9001 入口。切换和回退检查只连回环，携带旧 Host 验证跳转至票据指定的 HTTPS 门户，随后单独验证 HTTPS、SNI 和业务响应。切换前须更新三套 Nginx 配置和对应摘要，不能复用旧版配置。

专用策略使用 `task_usage.entitlements.dev9001_policy_version` 从 20 名所有者和独立 U 计算版本。打包、启动和新配额预约均核实名册。门户与 M3 共用每户每分钟 120 次受计量任务的预算，每户最多 4 笔活动账本操作。A–T 为会员，仅 chemistry_small 每 UTC 月 50 次，其他池为零。U 为免费对照，全部池为零。其他用户继续接受会员校验，保留原计量和历史记录，不进入本策略。普通进程不能加载该专用版本接受新预约，Worker 仍可按原版本结算已受理任务。写入策略库不会开启现用旧 API 的全站额度开关。旧 API 不执行这份专用额度，切换前保管新账号凭据。回退前须冻结这批账号并撤销会话，详见[切换步骤](cutover.md)。

```bash
python -IB scripts/dev9001_release.py stage --dev-root "$DEV" \
  --ticket "$TICKET" --ticket-sha256 "$TICKET_SHA" --web "$WEB" --plan "$PLAN" --policy "$POLICY"
```

票据、原始计划、策略以及后续包和回执应为规范绝对路径的 0600 单链接普通文件，归执行用户所有。票据为以下字段组成的 JSON 对象，拒绝多余字段。配置只在私有目录交付。

| 字段 | 值 |
| --- | --- |
| environment、mode、scope_sha256 | dev-9001，冻结的 cpu 或 gpu 模式和对应的范围摘要 |
| revision、tree | 受信的应用提交和树，须与干净检出或直接更新的独立工具提交父版本一致。主线合并、远端 CI 和镜像来源审批仍要独立核实 |
| parent、agent | 默认同一域下不同的真实 HTTPS 主机名，均使用 9001 端口。不得使用演练源 |
| update_mode、tool_revision | 仅用于 HTTP 直接更新，前者固定为 `direct-no-backup`，后者仅在工具提交单独固定时提供。详见[直接更新](direct_update.md) |
| images | 直接更新仅含 backend、worker、edge。默认流程另含 supervisor、router、gateway、m4。均使用本地不可变镜像 ID。形如 sha256 加冒号和 64 位小写十六进制。逐个核对 revision、tree 标签，不拉取 |
| web_sha256 | 三包原始 manifest.json 的 SHA-256，使用原工具逐个核对成品和回退来源 |
| plan_sha256、policy_file_sha256 | 原始计划和非示例策略文件的 SHA-256。包另给出与数据库对照的规范化策略摘要，以及逐户绑定的文件系统 UUID 集合摘要 |
| existing_volumes | 已有专盘必须为 21。首次安装经独立核实没有旧专盘时填 0，不能用此值掩盖缺盘 |

输出包包含 closed 与 rollback 入口、路由参数、组件环境片段、旧目标和只读依赖。路由配置中的 enabled 是独立路由进程的必需参数。全局授权、逐户授权、入口对外切换均未执行。隔离门户不自动启用，U 常闭。默认所有设备均不可见。不得原样启动该配置或直接继承上游镜像的全卡声明。GPU1 原平台和 GPU0 模型服务需各自核定，M4 仅在明确获准后绑定唯一物理 UUID 并映射到容器内索引 0。未经授权不能自动选卡。

包不含 DSN、密钥、证书或账户列表。另在受控环境按[专用运行条件](README.md)核实实际数据库角色和策略、证书双域、Secure Cookie、M2/M3/M4、主管、单 Worker、监控与 MCP、模型、备份恢复能力及资源预算。硬件和真实服务健康不能由包证明。

## 交接校验

```bash
python -IB scripts/dev9001_release.py deploy --package "$PACKAGE" --package-sha256 "$PACKAGE_SHA" \
  --receipt "$RECEIPT" --receipt-sha256 "$RECEIPT_SHA"
python -IB scripts/dev9001_release.py L1 --package "$PACKAGE" --package-sha256 "$PACKAGE_SHA"
python -IB scripts/dev9001_release.py L2 --package "$PACKAGE" --package-sha256 "$PACKAGE_SHA" \
  --receipt "$B1_RECEIPT" --receipt-sha256 "$B1_RECEIPT_SHA"
python -IB scripts/dev9001_release.py L3 --package "$PACKAGE" --package-sha256 "$PACKAGE_SHA"
```

这四个命令只检查或生成对应操作的交接材料。输出中的 resume、activation_permitted 和 live_changes 均为 false。紧急关闭入口和保护现场不依赖模型、配额剩余、B0 或 B1 可用。缺失发布包时仍要从外部保持维护状态。

- **deploy** 只选择 closed 门户。获准后先停止新入口、签票、续签和预热，持久停写，核实同一 actor 与版本，排空业务，再封存 B0。持久任务 CLI 的状态不包含全部内存任务。必须从固定 API 实例采集内部部署状态，不能通过公共入口暴露。
- **L1** 用 closed 封入口，调用[紧急全闭](close_access.md)，另核实旧票据、委派、流、排队、已开始的结算和实例释放。名册内的门户 RF 和按性质查询会受授权关闭影响。
- **L2** 收回写入并保留 B1。无法确认所有任务结算、数据兼容性或新写者退出时保持维护。仅列出冻结的旧 API 与唯一 Worker 接管顺序。旧 Vite 继续停用，回退门户须经已验证的 platform.sock 连接旧 API。旧 TCP 接口不能直接代替 UDS。核对身份、授权、Cookie、健康、任务和写入后再独立决定是否允许开放。旧容器不能恢复原身份时停止，禁止套用其他 ID。
- **L3** 保持全站维护，先保全写后现场与增量，向独立目标恢复，追平确认写入。不得在原位用 B0 覆盖 B1。数据库角色、ACL、代次、对象、账目、回执和写入差距不清时禁止重开。

### 回执格式

deploy 与 L2 均需 environment、operation、package_sha256、scope_sha256、actor、status、inflight、all_closed 和 B0。status 采用内部部署状态原结构，要求版本 5，13 类活动任务完整且为零，drain 已开启并绑定本 actor 和发布 SHA。inflight 必须覆盖脚本 INFLIGHT 的全部字段，逐项为整数零。all_closed 需另行审核授权及入口确实全闭。deploy 还要求 old_targets 等于原始三目标映射。

B0 和 B1 分别有 kind、revision、cutoff、domains 和 volumes。cutoff 为同一停写截止点的 UTC 微秒整数。domains 中 database、roles、files、objects、jobs、receipts、config、versions 每项含同一 cutoff 与 sha256。volumes 为按 a 到 u 排列的对象，每项另含 filesystem_uuid、generation。只有首次安装的 B0 允许明确传空对象。已追平的增量要纳入各域的受信清单。工具核对摘要字段与一致性关系，原件校验和还原能力另行核实。

L2 另需更晚的 B1、parent_b0_sha256（按 dev9001_scope.digest 对 B0 计算）、compatible、new_writers_stopped、legacy_api_id、rollback_web_sha256（三包清单摘要）及 legacy_socket_check_sha256（独立复核的[旧 API 接线契约](rollback.md)摘要，运行健康需另验）。CPU 回退还需显式 accept_cpu_degradation 为 true。测试中的合成回执仅用于格式与失败路径检查，不可用于实际切换。
