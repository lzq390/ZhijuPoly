# 9001 隔离候选的本地检查

本目录只提供离线校验和显式启用的组件。未提供开发站切换命令。默认的门户构建、旧站路由和监控启动参数保持原值，不能把它们直接用作 9001 隔离部署配置。

## 离线复现

从仓库根运行。需要 Python 3.11 及 backend/requirements-ci.lock、Node 22、frontend 中已安装的 Playwright 和 Chromium、完整 npm 离线缓存、Nginx、OpenSSL 和 Linux bubblewrap。回退包依赖旧工作台 Git 对象 `e06ca81ae088350a146e6eefbe98e4b750ab2880`。输出目录必须位于仓库外且尚不存在。下列 .test 域名仅用于测试。

```bash
python -m pytest scripts/tests/test_build_dev9001_web.py scripts/tests/test_dev9001_{scope,registry,water}.py ops/openscience-per-user-dev/dev9001/
node --test ops/openscience-per-user-dev/dev9001/router.test.mjs
python ops/openscience-per-user-dev/dev9001/check_edge_nginx.py
python ops/openscience-per-user-dev/dev9001/check_edge_nginx.py --monitoring
release="$(mktemp -d)/web"
python scripts/build_dev9001_web.py --parent https://app.dev.test:9001 --agent https://agent.dev.test:9001 --output "$release"
node frontend/scripts/verify-dev9001-cache.mjs "$release"
```

复核时按构建命令补充 `--verify-sha256 "$EXPECTED_SHA256"`，使用独立记录的摘要。需要同一 Git HEAD。构建工具在固定旧源上仅替换三份测试、助手停用文案及外部字体引用。缓存检查会新建只有回环接口的网络命名空间，以临时证书连续切换 R、S、I、R、I、S、R，检查 14 次加载和 6 个旧标签页的首次延迟加载。三个包保留本批全部带摘要的静态资源，同名异内容会中止构建。入口 HTML 禁用缓存和条件命中。跨批次升级仍要单独保留旧资源并复测。浏览器六场景使用合成登录和助手响应。

在一次性 CI 环境运行 `scripts/ci/test_openscience_m2m3_authority.sh`。该作业需要自己独占 /m2pg，先完成 M2、M3，再新建 PG16 克隆库 nexpoly_dev9001_test。只在此库安装 0001 和 0002。0003 至 0009、0012 的 DDL 及独立环境约束在强制回滚事务中验证，0010、0011 应拒绝目标。应用登录与签票分别经 Uvicorn Unix 套接字，测试客户端模拟边缘转发。不要向开发库执行旧站初始化或复用旧站名单。

## 组件约定

- `edge.py` 只渲染配置，默认 closed。门户静态目录为 /srv/dev9001/www/{closed,isolated,rollback}，两域使用同一可信证书的不同 DNS 名。精确签票 POST 只在 isolated 转发，平台业务走 platform.sock，助手走 router.sock。监控参数默认关闭。原 Vite 的 MCP 代理尚无替代。
- 仅受信边缘和对应进程可访问 /run/dev9001。限制目录属主与组，禁止向工作区挂载该目录。Uvicorn 必须走专用 UDS 并关闭通用代理头信任。边缘覆盖 Host 相关转发头和客户地址。两个服务使用同一开发会话、专属 Secure Cookie nexpoly_dev_9001、仅门户的 ALLOWED_ORIGINS 和相同的 OPENSCIENCE_DEV9001_PARENT_ORIGIN、OPENSCIENCE_DEV9001_AGENT_ORIGIN。旧 HTTP 例外不能继承。
- 授权服务使用 OPENSCIENCE_M2_ENVIRONMENT=dev-9001，设置独立 OPENSCIENCE_M2_ROUTER_TOKEN_FILE，禁止传 seed、管理 DSN、M3/M4 旧启动项。只处理签票、兑换、复核。登录提示不授予权限。监控需单独配置 dev9001.parent_origin 与 dev9001.agent_origin，原三人白名单保持有效，启用时必须传独立配置、--dev9001 和匹配的边缘 --monitoring。
- 路由配置仅接受 environment=dev-9001、enabled=true、public_origin、单一 parent_origins、quota_files=true、socket_dir、supervisor_socket、service_token_file、registry_json、ui_root 和 30 秒启动期限。目录由路由运行用户持有，权限 0700 或 0750。authority.sock 与 workspaces/supervisor.sock 必须先就绪。路由启动读取并固定 registry_json，交接时核对部署、用户、工作区、UID/GID、盘 UUID、运行代次和令牌摘要。令牌轮换后原页面必须重新授权。路由联合测试用替身返回运行实例及卷状态。

## 新站登记与冷恢复顺序

以下是离线验证的接口约定。现有开发服务、旧容量站和生产共享助手均不在操作范围内。

1. 在一次性 PG16 内，先用 `authority_db.install` 安装关闭的授权关系，再以约定顺序调用 `export_members(conn, owners)`。仅验证并导出已有绑定。双户为 A/B，扩容演练使用独立的 21 户登记，A–T 可获权，U 作为容量对照。任何绑定或总开关已打开时拒绝导出。真实库尚需独立迁移与审批。禁止复制测试用户或在原注册表上改名单。
2. 在私有目录用 `dev9001_registry.py` 的 `--members`、`--backing-uuid`、`--low-mib`、`--recover-mib`、`--output` 固化计划。两个输入身份文件均须是 0600、单链接、当前用户所有的绝对路径。主管 `init` 同时传 `--dev9001-plan` 和 `--candidate-members`。路由的 `registry_json` 只指向该计划，切勿传可变的 registry.json。双户指定 `--max-active 2`，21 户指定 `--max-active 20 --memory-profile interactive`。两者均以格式 6 开始，不接受实例请求。
3. 主管根目录为专属 0700 持久目录，在路由和主管的命名空间使用相同规范路径，例如 `/run/dev9001/workspaces` 上的独立挂载。不得用软链接或旧站套接字别名。边缘只获其所需套接字权限。数据盘必须是另一块已确认 UUID 的 ext4。每户另建 3 GiB 文件系统，用户硬限 2,000,000,000 字节。仅镜像逻辑容量即 6 或 63 GiB，还需预留恢复水位、元数据、快照、备份、Docker 和共机安全余量。随机分配的 UID/GID 在目标机上还需做冲突检查。
4. `candidate_direct_volumes.py` 仅接受全新介质目录。通过挂载与容量检查后独占写入 dev9001-source.json，再创建固定 UUID 的独立盘。中断时保留现场，严禁删掉占用记录自动重试。独立守护和看门狗必须先确认全部卷与配额。主管 `register-quota-direct` 进入格式 7 后仍需闭写。首次建盘、特权挂载和重挂均需在授权的独立影子机验证。
5. 先初始化 `oncall_receiver.py --dev9001-registry <主管根目录> init`，用专属 systemd 套接字向同参数的 `serve` 传入 `host-watermark/oncall.sock`，权限 0600。启动专属主管轮询后按计划配置水位和该告警地址。验证回执、磁盘异常闭写及恢复后再放行。冷重挂先停流并清空租约与实例，保留介质、计划与注册表，旧守护退出，替换守护保持全部组配额门关闭。显式 `--reattach` 核对持久身份并清除原水位放行，须重新配置及复核。
6. 当前实例仅转发私有 Unix 通道，不启动示例模型，也拒绝继承旧 M3 配置。工作区模型、Tg 工具和受控计量仍需单独接线。平台结构工作台助手另需 Responses 通道。繁忙时只有服务端确认未派发且额度已释放，才提示用户重新提交，新提交需重新选择图片。未知结果仍复用原请求键。

上线前仍要核实独立站点 DNS 与证书、可信镜像及冻结资产、开发库迁移与恢复、用户到卷和运行身份的映射、按户资源上限、原业务计量和受控真实任务。这里的登录及路由测试不能作为真实 20 户性能证据。
