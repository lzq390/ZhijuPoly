# 9001 直更前的 Lab 与停写登录

`direct_roles.py` 是独立的 PostgreSQL 16 维护模块。导入模块、运行单元测试或调用 `plan` 都不连接数据库。模块没有命令行写入入口，不读取环境中的管理员连接，也不改变现有登录、业务数据、停写状态或隔离开关。只有调用方显式提供已授权的维护连接和两份独立凭据，再调用 `install` 才能建角色。没有维护权限时只保留离线方案。

## 输入与顺序

1. 在应用启动、停写操作和开发库扩展安装之前，用独立受控的账号配置来源确定 `role_revision`。它是生成这对登录名时固定的完整 40 位小写 Git 提交号。后续发布提交变化不能触发重命名或重新开户。`plan(role_revision)` 输出两份无口令的授权清单，名字分别为 `dev9001_lab_<前七位>` 与 `dev9001_control_<前七位>`。与私有 API 配置中的 Lab 用户和 `release/control.json` 的用户逐项核实。原 Lab 用户仍留给旧站。
2. 需要实际维护时，调用方须独立核验 9001 开发库容器、其本地 Unix 套接字、集群标识、数据库 OID、维护登录及操作权限。用已核实的信息构造 `Target(socket_dir, system_identifier, database_oid, operator, role_revision)`。不得从未经核实的待操作连接现采身份再用于自我批准。连接应为专用、空闲、默认元组行格式，目标是本地 5432 套接字上的 `nexpoly_dev`。拒绝 TCP、身份切换、错库、未授权角色、非原始平台迁移账本和已经安装的隔离扩展。
3. 先调用 `inspect(conn, target=target)`。只读检查若返回 `absent`，表示两个角色均不存在。返回 `verified` 仅表示预期名称、角色属性和所查权限符合要求，不能证明登录来源和凭据有效。一旦重名、已有部分角色或校验失败，不得接管、改密、删号或自动重试。
4. 独立获准后仅对全新的一对角色调用 `install(conn, target=target, lab_password=lab_secret, control_password=control_secret)`。使用各自受控输入中的随机令牌字节串，长度 32 至 128，仅含 URL 安全字母数字、下划线和连字符。核实它们各自独立于现有凭据。不要将令牌放入命令行、日志或报告。客户端通过 libpq 生成 SCRAM 校验值，数据库语句仅携带校验值。校验值亦是敏感信息，操作前须确保数据库日志、审计与 SQL 跟踪均有相应保护。
5. 模块将建角色、列授权和权限复核放入同一事务，拒绝超权、角色成员关系、对象所有权和多余的公共业务授予。PG16 委托的建角色权限可能自动产生管理成员关系，校验失败会回滚。若提交结果不明，重新只读核对并保留现状。必须另行验证实际 SCRAM 登录，不能仅依赖目录检查。
6. 开发扩展安装时向 `runtime_db.install` 的 `control_login` 提供这次核验的停写用户名，由现有安装程序增加 M2 两张表的开关读取列，再用 `runtime_db.verify_closed` 校验。扩展安装后用该校验和 API 运行时的 `check_database` 复核，不重复调用预安装工具。停写凭据仅交给切换执行器，不能放入 API、Worker 或入口的环境。

## 角色边界

| 登录 | 允许的业务访问 |
|---|---|
| Lab | CONNECT、lab 模式 USAGE、项目与测量两表 SELECT，测量表 10 个业务列 INSERT。禁止指定 ID、操作序列、更新或删除 |
| 停写 | CONNECT、governance 与 polymerization_batch 模式 USAGE、停写表 SELECT 及 6 列 UPDATE、Worker 状态表 3 列 SELECT。扩展安装前无 M2 权限 |

两个登录均为 NOINHERIT，不具备建库、建角色、复制、超级用户或绕过行安全权限。模块不会扩大其他登录或 PUBLIC 的权限。角色属于 PostgreSQL 集群，业务授权检查针对 `nexpoly_dev`。其他数据库的访问策略和已有 PUBLIC 默认权限保持不变。
