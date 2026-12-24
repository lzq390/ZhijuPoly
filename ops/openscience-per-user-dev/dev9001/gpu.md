# 9001 的 M4 与 GPU1 清单

[9001 发布包](release.md)默认关闭 GPU。CPU 切换不创建 M4，不申请 GPU1。以下仅说明后续单独授权启动时的接口。上线前仍须核对镜像、模型资产、GPU0 归属与余量、运行权限和服务健康。清单通过不能证明 GPU0 没有其他进程。

## 容器与会话

1. 对照独立审核的完整物理 GPU0 UUID 和 M4 镜像 ID。按发布包的 M4 环境片段保留专用运行标志、离线模型与队列。替换默认关闭的两个可见性字段，每个只出现一次。Docker 使用 `--gpus device=<完整 UUID>`、`--runtime=runc`、`--network=none`、`--read-only`、`--cap-drop=ALL`，禁止特权、额外设备、GPU 注册标签和 MPS。使用经过核对的 bind 或 tmpfs 挂载，禁止设备目录和 Docker 套接字。
2. 先单独启动并核实 M4。保留 Docker 创建回执中的完整小写容器 ID。仅向标准 GPU1 受控会话启动进程提供 `NEXPOLY_DEV9001_M4_CLAIM=<64 位容器 ID>@<完整 GPU0 UUID>`。不要把该值写入共享环境或生产配置。直启模式拒绝此参数。控制器状态中的 `dev9001_m4_claim` 可供核对。
3. 控制器、MPS 启动检查及 Broker 准入使用同一绑定。每轮核实物理 0 号卡，在两次 Docker 检查中保留容器身份和独立 GPU0 声明。GPU0 不进入候选表、租约和 MPS。GPU1 仍需通过进程、Docker、systemd、MPS 和策略检查。缺失、重建、检查期间身份变化、混用设备、全卡或矛盾声明均会阻断。管理员专属清单不可用时保持 GPU1 关闭。
4. 回退先排空并停止 GPU1 会话，后停 M4。重建后必须重新核对完整 ID 和 UUID，旧绑定不能复用。已运行的旧会话不会动态读取新绑定。

| M4 环境项 | 唯一允许值 |
| --- | --- |
| NEXPOLY_DEV9001_RUNTIME | 1 |
| M4_LOCAL_MODEL | qwen2.5-7b-instruct |
| M4_LOCAL_MODEL_QUEUE | 1 |
| NVIDIA_VISIBLE_DEVICES | 与 Docker 唯一 DeviceID 一致的完整物理 GPU0 UUID |
| NVIDIA_DRIVER_CAPABILITIES | compute,utility |
| CUDA_VISIBLE_DEVICES | 0，容器内唯一逻辑设备 |

## 离线回归

在仓库根使用项目测试环境运行 `PYTHONPATH=backend:.:scripts python -m pytest -q scripts/tests/test_dev9001_gpu.py`。测试替换 Docker、NVML、systemd 与 MPS 外部接口，覆盖清单身份、权限、重复检查和 GPU1 保护。此回归不启动任何真实 GPU 服务。
