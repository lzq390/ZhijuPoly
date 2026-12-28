# 9001 HTTP 候选容器请求

`scripts/dev9001_candidates.py` 只处理 CPU 模式、已有 21 块专盘、固定 HTTP 地址与 9001 端口的关闭入口。命令行只做离线复核。常规更新和直接更新均保持原票据中的模式。单独调用的 `create_monitored` 和 `create` 函数仅接受[直接更新](direct_update.md)票据，有权在已有本地镜像上创建四个容器。两条路径均不连接数据库，不导入镜像，不启动、停止、替换或删除容器。

## 受控输入

先依照[发布包要求](release.md)从干净检出生成并独立核验 `package.json`，以[切换文档](cutover.md)中的最终发布目录作为 `D`。固定完整绝对路径，移动目录会改变回退桥摘要和挂载。目录归执行账号所有，权限 0700。私有文件须为 0600、单链接。预建时 `closed`、`rollback` 和 `control` 为空；勿预置套接字或把密钥放入它们。此阶段还没有 `state.json` 和正式 `inventory.json`。

| 路径 | 内容 |
|---|---|
| `D/package.json`、`D/web/`、`D/closed.conf`、`D/rollback.conf` | 已校验的发布包原始字节、三版门户与两份原始配置 |
| `D/control.json` | 独立停写身份，仅由宿主读取 |
| `D/inputs/` | 计划、策略、三个服务密钥与 `worker.pgpass`。口令文件只允许一行，需精确对应 Worker 在开发库的服务登录 |
| `D/../inventory.partial.json` | [清单](cutover.md)去掉 `package_sha256` 和 `candidates`。直接更新还需去掉 `candidate_plan_sha256`。HTTP 的 `ca_sha256` 必须为 null |
| `D/../legacy-api-mounts.json` | 冻结旧 API 的原始 `.Mounts` JSON 数组，仅需挂载投影。按目的路径重建字典，对照范围内的 `mounts_sha256`。禁止保存完整 inspect 输出 |
| `D/../separate/api-dsns.json` | 仅 Auth、App、Service 和 Lab 四个环境变量名到连接串的映射。禁止把真实值放到命令参数、示例、工单或报告 |

各路径用规范的绝对路径访问。所需摘要分别取自受控的发布、资源和凭据记录。数据库角色的实际授权需在创建前另行核对。直接更新仅需要 backend、worker 和 edge 镜像。若工具和应用位于不同提交，按[发布包要求](release.md)固定 `tool_revision`。

## 离线复核

```bash
python -IB scripts/dev9001_candidates.py --directory "$D" \
  --package-sha256 "$PACKAGE_SHA" --inventory-sha256 "$PARTIAL_INVENTORY_SHA" \
  --dsns-sha256 "$DSNS_SHA"
```

默认仅显示摘要与角色。显式传入 `--write-plan` 会在 `D` 的父目录独占新建私有文件 `candidate-plan.json`。该文件包含本机挂载路径，不对外发布。它没有 DSN 值或口令，不能原样提交给 Docker。变更输入或密钥后重新核对摘要，保留先前的审核记录。

- `new-api` 通过私有套接字检查健康。仅挂载固定的三个旧 API 只读数据源、业务作业目录、API 所需的独立文件与两个套接字目录。四个连接串只在内存组装时进入请求，经本机 Unix 套接字传给 Docker。引擎会将 API 环境保存在容器元数据中。限制引擎访问，不得记录完整检查输出。
- `new-worker` 从独立只读口令文件读取密码。仅共享业务作业目录和只读权益策略。API 与 Worker 都不发布端口。
- `closed` 和 `rollback` 使用独立套接字目录和各自配置，只读挂载门户。两者都声明同一 9001 端口，只能按切换顺序使用。回退桥摘要绑定固定旧 API、旧镜像、旧提交和回退套接字。

## 直接更新的预建接口

受控本地适配器可在复核时调用 `prepare(D, package_sha256, inventory_sha256, dsns_sha256, legacy_mounts=mounts)`。传入的挂载数组仍须匹配原范围摘要。`Prepared.plan` 返回供复核的副本。`Prepared.request(role)` 只生成内存中的名称和完整请求体，禁止记录或保存该请求体。Docker 对 API 环境变量有管理访问权，须限制引擎访问者。

完成发布包、数据库权限和计划复核后，由受控调用方按[容量预检与监控](disk.md)建立监控窗口，保留 76 GiB 水位和业务增长预算。传入的 `plan_sha256` 是复核过的计划原始字节的 SHA-256。传入的 `inventory_sha256` 是部分清单的摘要。推荐调用 `ids, report = dev9001_candidates.create_monitored(D, package_sha256, inventory_sha256, dsns_sha256, plan_sha256)`。该入口在本批预留 1 GiB 新增空间，独占操作锁，并在每个容器请求前后复核余量。报告记录最低观测值和采样次数，不能作为后续启动授权。已有外部监控窗口时，可用下列底层接口，避免重复加锁。

```python
def gate(role):
    guard.check()
    return True

ids = dev9001_candidates.create(
    D, package_sha256, inventory_sha256, dsns_sha256, plan_sha256, gate=gate
)
```

每项前后均调用 `gate(role)`，只有明确返回 True 才能继续。容量不足、监控异常或身份变化时停止后续请求。在途引擎操作仍可能完成。每次重新核对原站、镜像、受保护端口及输入，再串行请求本机 Docker。容器需处于 `created`，无进程和已发布端口。逐一检查实际镜像、只读根文件系统、挂载、环境变量、命令和健康探针。

使用 `D` 父目录上的独占文件锁。私有检查点 `D/../candidate-create.json` 保存已核验 ID、待确认角色、引擎已返回的待核验 ID、计划摘要和本次创建标识。标识作为附加标签写入容器，不包含凭据。中断后核对原件，以相同受控输入重试。仅当创建标识、完整配置和状态都相符，才可继续未确认的请求。已有 ID 消失、名称冲突或计划改变时拒绝替换。如果引擎在创建响应中返回警告，检查点只保存拒绝标记及待复核 ID，重试仍拒绝接管。不得删除检查点、改写标记或因容器存在而解除拒绝。

全部核验通过后返回角色到完整容器 ID 的映射。交接方在相同目录锁保护下，以独占新建方式写入正式 `D/inventory.json`，补入 `package_sha256`、`candidate_plan_sha256` 和 `candidates`。保留原检查点、原始计划和私有输入。已有正式清单或切换状态时禁止再预建，不能自动放流。
