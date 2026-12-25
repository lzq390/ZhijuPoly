# 9001 回退门户与旧 API

默认使用下文的 HTTPS 配置。另选[受控 HTTP 模式](release.md)时，全程保持同一种协议。回退桥使用 `--http-dev`，固定同一 IP 和 9001 端口，检查 HTTP Origin 及代理头，使用单独的 HTTP 登录 Cookie。无需 TLS 文件和挂载。入口检查只连接回环并指定原 Host，禁止跳转，验证门户内容、健康、内部路径、签票和 `/assistant/` 均符合关闭状态。旧 API 不识别新版会话域，回退后需要重新登录。两套方案均须执行停写和撤权。

仅用于 [L2 回退](release.md)。旧前端容器和共享助手的代理始终停用。回退静态包以 `e06ca81ae088350a146e6eefbe98e4b750ab2880` 为基础，经 `build_dev9001_web.py` 的受限补丁构建。助手入口保持关闭。旧 API 基线为 `3cbec96aebe90a3490160fa20bce0b4b1d949755`。原平台内置助手的 HTTP 流仍由旧 API 处理。

## 接线

1. 回退边缘容器沿用 `edge.render(parent, agent, "rollback")`。门户和助手分别用同级 HTTPS 主机名、同一 9001 端口。边缘按证书主机名、SNI 和含端口的 Host 选站，拒绝签票、助手站点和内部运维路径。禁止启用旧 Vite。
2. 仅将发布目录下的 `rollback/` 只读挂入回退边缘的 `/run/dev9001`。宿主目录归操作用户所有，权限 0700。回退和新 API 必须使用不同目录。不可挂入 Docker 套接字，也不可与工作区共享。边缘进程须与宿主适配器使用相同的宿主 UID。
3. 仅获准执行 L2 后，由切换执行器以用户级临时单元运行 `rollback_bridge.py`。它只绑定该目录的 `platform.sock`，权限 0600，路径不超过 107 字节。拒绝覆盖任何已存在的对象。退出时只清理自己创建的同一套接字。无需常驻系统服务。
4. 出口固定到宿主 `127.0.0.1:18000`。执行器负责核对冻结容器、旧代码和挂载。适配器启动时和每条新 TCP 连接发送 HTTP 数据前，由宿主读取本机 Docker 的受限投影。完整容器 ID、镜像 ID、源码提交、服务归属、端口、健康、认证开关或启动代次不符时停止转发。不会按容器名寻找替代目标，也不会跟随重定向。

## 认证

浏览器只使用门户的 `nexpoly_dev_9001`，设置 Secure、HttpOnly、SameSite=Lax 和根路径，不设置 Domain。适配器只接受一个格式正确的专属 Cookie，不转发其他 Cookie 或客户端 Authorization。旧版登录和注册成功时核对原始 Set-Cookie 格式，保留令牌与有效期。注销仍由旧 API 撤销会话。请求间没有共享 Cookie 容器。

写请求须提供唯一且精确匹配门户的 HTTPS Origin。私有套接字还要求 Host 为带 9001 端口的门户主机，X-Forwarded-Proto 为 https。通过校验后，适配器将 Origin 映射为旧版开发认证要求的 `http://` 加同一 Host，将 Cookie 名映射为 `nexpoly_dev_session`。不向浏览器暴露旧 HTTP Cookie。旧 API 继续校验会话、X-Session-Context、X-CSRF-Token 和业务权限。保留计量和幂等请求头、原始查询串、下载范围及流式响应。客户端断开时取消正在转发的请求。

## 核对与交接

在具备冻结旧 API 的受控主机上，可使用锁定后端 Python 和干净工作树只读核对身份。参数来自独立核准的原站范围和发布清单。命令不会创建套接字、启动容器、调用业务或切换入口。

```bash
"$PYTHON" -IB ops/openscience-per-user-dev/dev9001/rollback_bridge.py \
  --parent "$PARENT" --agent "$AGENT" --api-id "$OLD_API_ID" --image-id "$OLD_IMAGE_ID" \
  --revision "$OLD_REVISION" --socket "$RELEASE_DIR/rollback/platform.sock" --check-only
```

`legacy_socket_check_sha256` 使用 `dev9001_scope.digest(contract)`，涵盖两域、冻结旧 API 身份、私有路径、出口、Cookie 名和适配器文件摘要。由独立复核者将该契约与测试记录关联后再用于 L2 回执。摘要本身仅绑定配置与代码，无法证明运行健康或数据兼容性。服务单元名采用 `nexpoly-dev9001-rollback-`、该摘要前 20 位和 `.service`。

切换执行器会通过专用套接字发送 `GET /health`，要求旧 API 返回 HTTP 200 及 `{"status":"ok"}`。随后通过真实证书核对 HTTPS 门户、健康、签票和助手拒绝，再核对唯一 Worker。任一失败均应保持维护。独立核对会话、写入和权限，保留 B1 与增量，确认恢复条件后再决定是否放量。若需要停用适配器，先关闭并排空回退边缘，再停止执行器绑定的用户级临时单元。套接字残留或进程身份不明时停止操作并核对归属。

离线回归使用临时 TLS、私有 Unix 套接字和合成会话，替代 Docker 和上游 TCP。不连接业务实例。

```bash
PYTHONPATH=backend:.:scripts "$PYTHON" -m pytest \
  ops/openscience-per-user-dev/dev9001/test_rollback_bridge.py \
  ops/openscience-per-user-dev/dev9001/test_edge.py
```
