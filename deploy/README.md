# AutoEval 部署入口

以下命令从仓库根目录执行。先按目标选择入口，只有准备或更新某种执行资源时才需要构建对应镜像。

| 目标 | 操作入口 |
| --- | --- |
| 启动本地平台 | 首次安装按 [Windows 本地部署](../.skills/deploy-autoeval/references/windows.md) 配置环境和证据卷。在仓库根运行 `docker compose --env-file deploy/local/.env -f deploy/local/compose.yaml up -d postgres temporal`，再用 `docker compose --env-file backend/.env -f deploy/local/compose.storage-durable.yaml up -d storage` 启动持久化存储。API、Worker 与前端见[快速启动](../README.md#快速启动)。 |
| 升级内网平台 | 按[升级手册](../docs/platform-update.md)选择提交、目标架构和新发布目录，再运行 `bash deploy/intranet/update-platform.sh build`。首次安装走[离线发布流程](../.skills/deploy-autoeval/references/intranet.md)。 |
| 准备执行节点 | 根据已登记资源的工具 family、镜像 ID 和挂载选择下表配方；工具 revision 与配置记录不同时平台只提示，不再单独阻塞，但正式验收仍建议记录实际版本。[资源准备](../.skills/deploy-autoeval/references/evaluation-bootstrap.md)列出各数据集前置条件。[DeepSWE 任务安装脚本](executors/deepswe/install-deepswe-tasks.sh)与[分析执行器 SSH 桥接](executors/analysis/analysis-docker-ssh.py)分别安装在其对应环境。 |
| 接入 Langfuse | 按[接入说明](../docs/langfuse-integration.md)配置服务端与客户端。[验收脚本](langfuse/acceptance/)按任务授权执行，[历史耗时回填](langfuse/maintenance/backfill-timing.py)独立运行。 |
| 使用本地 SSH 夹具 | 从仓库根构建 `docker build -f deploy/fixtures/ssh-sim/ssh-sim.Dockerfile -t autoeval-ssh-sim:local deploy/fixtures/ssh-sim`。启动标记为 `autoeval.role=ssh-simulator` 的 `autoeval-ssh-sim` 容器，仅映射 `127.0.0.1:2222:22`。然后在 `backend/` 运行 `uv run python ../deploy/fixtures/ssh-sim/setup_ssh_sim.py`。[本地恢复说明](../docs/development-recovery.md) |

已有开发环境可继续用 `--env-file deploy/.env` 调用新位置的开发 Compose。新环境从 [local/.env.example](local/.env.example) 建立 `deploy/local/.env`。开发项目 `autoeval-demo` 的 Moto 位于 9000；独立项目 `autoeval-durable` 使用外部卷 `autoeval-evidence-persistent`，在 9002 提供业务证据存储。宿主机需代 Docker 获取镜像时可使用 [pull_image_via_host.py](tools/pull_image_via_host.py)。

## 镜像配方

表内路径相对仓库根。`IMAGE` 表示本行构建产物的标签或完整 ID。单条镜像校验命令在构建后的镜像内执行，例如 `docker run --rm --network none --entrypoint sh "$IMAGE" -ec 'pip check'`。服务就绪和完整业务验收按对应手册另行执行。

| 配方及用途 | 构建上下文与输入 | 产物与验证 |
| --- | --- | --- |
| [本地后端](local/backend.Dockerfile) | 仓库根；Python 3.12、backend 源码和依赖锁 | API 与 Worker 共用的开发镜像。运行 `docker compose --env-file deploy/local/.env -f deploy/local/compose.yaml build api` 构建；镜像内运行 `python -c 'import autoeval.entrypoints.api'`。 |
| [内网后端](intranet/backend.offline.Dockerfile) | 发布源码根；固定 Python 镜像、`backend/wheels/SHA256SUMS` 及对应 wheels、迁移和工具锁 | 平台离线后端。运行 `alembic heads` 和 `pip check`，发布包同时记录提交与镜像 ID。 |
| [R13 准确率](executors/aisbench/r13-aisbench.Dockerfile) | 暂存目录含 `aisbench/.git`（525ed177）和 `adaptor/.git`（955089ab）；传入 `AISBENCH_BASE`。使用[源码准备脚本](executors/aisbench/prepare_r13_aisbench_source.py)核对锁定文件 | 携带固定 adaptor 的 AISBench 镜像，供下游作为 `ADAPTOR_IMAGE`。构建时校验两份源码及已安装 adaptor 的提交，镜像内运行 `autoeval-adaptor --help`。 |
| [性能评测](executors/aisbench/performance.Dockerfile) | 带 `.git` 的 AISBench 842d0dd6 checkout；配方指定含 AgentX 的基础镜像 | `autoeval/performance:842d0dd6`。运行 `python3 -m ais_bench.benchmark.cli.main --help`。完整命令见[性能测评](../docs/performance-evaluation.md)。 |
| [Harbor Agent 适配](executors/harbor/Dockerfile.aisbench-harbor-agent) | `deploy/executors/harbor`；固定的 accuracy-platform-linux 与 agent-platform-linux 镜像 | `autoeval/aisbench-harbor:d97a8e7-f59cb89-agent-container-fix`。运行 `/opt/venvs/harbor/bin/python -c 'from automationbench_adapter.agent import AutomationBenchOfficialAgent'`。 |
| [R13 基础 runner](executors/harbor/Dockerfile.r13-base) | 仓库根；传入带私有 daemon 的 `HARBOR_BASE` 和 R13 的 `ADAPTOR_IMAGE` | 派生配方使用 `autoeval/r13-harbor:locked-cli-runtime-path`。运行 `autoeval-adaptor --help`，检查含 `--preflight-only`。[后端说明](../backend/README.md) |
| [原生 DeepSWE](executors/deepswe/native/Dockerfile) | 锁定的上游运行时、AISBench、Harbor 和 Adaptor。基镜像、源码与 wheels 均按摘要校验 | 通用、DeepSWE、host-socket 三套镜像。见[离线构建与预检](../docs/deepswe-task-deployment.md#原生-deepswe-构建)。 |
| [egress sidecar](executors/harbor/egress/sidecar/Dockerfile) | [build_sidecar.py](executors/harbor/egress/build_sidecar.py) 从同目录清单核对基础镜像 ID，以 `sidecar/` 的副本为上下文并固定时间戳 | `autoeval/harbor-egress:timeouts-v1-amd64`。运行 `python deploy/executors/harbor/egress/build_sidecar.py`，输出 ID 须与清单相符。 |
| [SSH 模拟器](fixtures/ssh-sim/ssh-sim.Dockerfile) | `deploy/fixtures/ssh-sim`；Python 3.12 镜像及系统 OpenSSH 软件包 | 本地开发镜像 `autoeval-ssh-sim:local`。模拟器启动后运行 `docker exec autoeval-ssh-sim sshd -t`。 |

### R13 Harbor 的构建顺序

当前 DeepSWE 使用上游 agent-runtime 构建通用 Runner，然后加入离线 Agent 依赖包，最后派生 host-socket Runner。安装到节点时按构建输出 `images.json` 核对完整镜像 ID 和归档摘要。
