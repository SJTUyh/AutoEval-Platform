# AutoEval Platform

<p align="center">
  <img src="./frontend/public/brand/autoeval-logo.svg" alt="AutoEval 智能测评平台" width="300" />
</p>

AutoEval 面向单团队、单工作空间。控制台提供「精度测评」和「性能测评」两个页签。精度测评按数据集查看样本与评分证据；性能测评用 AISBench 测量模型服务在指定负载下的吞吐和延迟。两类作业都在「任务管理」跟踪，在「报告管理」查看结果。平台使用 React、TypeScript、Vite、FastAPI、Temporal、PostgreSQL 和 S3 兼容对象存储，当前用于受控开发与演示。

已有演示环境的用户可连接 VPN 后打开 [AutoEval](https://179.214.2.3/) 或 [Langfuse](https://179.214.2.3:8443/)。首次访问所需的证书和代理设置见 [Langfuse 接入说明](docs/langfuse-integration.md)。

[本地界面导览](#本地界面导览) · [当前能力与验证范围](#当前能力与验证范围) · [快速启动](#快速启动) · [跑通一次测评](#跑通一次测评) · [问题排查](#问题排查)

## 本地界面导览

以下为本地 v1.0.0 前端的实际页面。浏览器使用演示身份、标准仓样例和模拟任务与报告数据。图中分数仅用于说明界面。

**首页**

![首页的精度测评入口、最近任务与最近报告](docs/screenshots/v1.0.0/home.png)

<details>
<summary>控制台与测评配置（5 张）</summary>

在控制台选择精度或性能测评。需要维护输入时，进入测评配置，核对整库预览中的提交号、配置组和文件，再确认登记。

**精度测评**

![选择模型服务、数据集和样本清单](docs/screenshots/v1.0.0/accuracy.png)

**性能测评**

![选择推理模式、执行节点和负载参数](docs/screenshots/v1.0.0/performance.png)

**标准配置**

![远程同步、离线导入和已登记版本](docs/screenshots/v1.0.0/standard-inputs.png)

**整库预览**

![同一提交下各模型和基准的文件明细](docs/screenshots/v1.0.0/import-preview.png)

**自定义配置**

![维护自定义配置的测评参数](docs/screenshots/v1.0.0/custom-config.png)

</details>

<details>
<summary>任务管理与执行证据（4 张）</summary>

从任务管理打开任务，先看执行进度，再查工具快照。样本有多次尝试时，可以打开对应尝试的证据。

**任务管理**

![任务状态、资源和报告入口](docs/screenshots/v1.0.0/tasks.png)

**任务总览**

![运行阶段和样本执行记录](docs/screenshots/v1.0.0/task-overview.png)

**监控快照**

![工具运行状态和快照列表](docs/screenshots/v1.0.0/monitor.png)

**Case 证据**

![单次尝试的状态与错误信息](docs/screenshots/v1.0.0/case.png)

</details>

<details>
<summary>报告管理与数据集结果（3 张）</summary>

从报告列表进入总览，查看清单范围与基线对比。打开数据集结果可进一步核对该数据集的样本和评分。

**报告管理**

![报告筛选和报告列表](docs/screenshots/v1.0.0/reports.png)

**报告总览**

![GPQA Lite 样本范围与准确率对比](docs/screenshots/v1.0.0/report-overview.png)

**数据集结果**

![单个数据集的评分概况与比较基线](docs/screenshots/v1.0.0/dataset-result.png)

</details>

<details>
<summary>测评榜单与数据工作台（2 张）</summary>

榜单可按数据集、指标和来源筛选。管理员在数据工作台维护候选成绩、来源及评审记录。

**测评榜单**

![同一数据集下的成绩和测评条件](docs/screenshots/v1.0.0/leaderboard.png)

**数据工作台**

![榜单录入、评审与历史记录](docs/screenshots/v1.0.0/workbench.png)

</details>

## 当前能力与验证范围

| 能力 | 已有记录覆盖的范围 |
| --- | --- |
| 多数据集串行与并行 | GPQA、MMMU-Pro、DeepSWE 和 AutomationBench 的四路并行已验证控制台提交参数（浏览器模拟）及 Worker 调度（独立 PostgreSQL 配合模拟容器接口）。同一 SSH 节点上的并发实测覆盖两个 AISBench 作业，四个正式容器同时运行仍需独立证据。[R13 验收记录](docs/r13-acceptance.md) |
| GPQA Diamond | 真实模型在 20 题 Lite 清单上完成 20 题、答对 18 题，可回看 Case、报告、分析与入榜记录。90% 仅适用于该清单。[真机验收与录屏](docs/live-e2e-gpqa20-2026-11-16.md) |
| AutomationBench 与 Langfuse | 已验证单样本原生执行、自动导入和从平台打开 Agent 轨迹。评分修复用已有产物复核，原任务保留失败历史。[真机验收与限制](docs/automationbench-langfuse-acceptance-2026-11-17.md) |
| AISBench 性能测评 | 普通推理和 AgentX 单档 smoke 各完成一次真实 SSH 作业，已核对原生指标与对象存储中的 CSV。900 秒正式 benchmark、Weka full 和极光资源仍待实测。[两次真实作业验收](docs/performance-acceptance-2026-11-23.md) |
| 续跑与单 Case 重试 | 原任务可预览、确认新轮次并查看分片日志及各轮报告。实际受理取决于部署开关、冻结资源和历史请求核对结果。[受理条件](backend/README.md#续跑与单-case-重试) |
| 多数据集报告与榜单 | 报告按数据集展示清单范围、准确率和可比基线，历史报告可按版本回看。入榜还需核对证据并评审。[报告修订](docs/task-report-recovery.md) · [榜单规则](docs/leaderboard-best-selection.md) |

阅读延迟与吞吐时，请使用性能报告中的原生指标。任务总耗时还包含排队、环境准备与归档。极光资源、正式身份与生产发布门禁仍待专项验收。[吞吐探测验收范围](docs/probe-live-acceptance-2026-11-16.md)

## 快速启动

在页面面包屑右侧打开「外观设置」，可选择预设主题色、输入六位十六进制颜色，或切换左侧文字栏、左侧图标栏和顶部横栏。选择保存在当前浏览器。宽度不超过 600 像素时使用横向文字菜单，回到桌面宽度后恢复所选布局。

控制台提供紫色（默认）、蓝色、青绿色和金黄色四种预设。切换主题后，模型服务来源的选中态、性能测评选项、提交按钮和当前页码会随之更新。使用金黄色等浅色主题时，实心主按钮会自动使用深色文字。[前端主题色规则](AGENTS.md#前端主题色)

### 打开本地页面并检查依赖

准备 Node.js 22+、Python 3.12、uv、Docker / Docker Compose，以及可访问的 PostgreSQL、Temporal 和持久化 S3。首次从 `backend/.env.example` 建立 `backend/.env`，填写本地连接参数。已有配置请保留。开发 Compose 中的 Moto 用于协议测试，真实测评证据使用持久化存储。[后端配置](backend/README.md) · [部署入口与镜像索引](deploy/README.md) · [存储启动与恢复](docs/development-recovery.md)

在仓库根目录打开 PowerShell，确认目标数据库，已有数据先备份，再启动 API：

```powershell
cd backend
uv sync --frozen --python 3.12
uv run alembic upgrade head
uv run python -m autoeval.infrastructure.bootstrap storage
uv run uvicorn autoeval.entrypoints.api:app --host 127.0.0.1 --port 8000
```

从仓库根目录打开第二个终端启动前端：

```powershell
cd frontend
npm ci
npm run dev
```

打开 [本地控制台](http://127.0.0.1:5173/) 和 [API 就绪检查](http://127.0.0.1:8000/health/ready)。页面可访问且就绪检查返回 HTTP 200，说明前端和 API 依赖已就绪。若返回 503，先检查数据库、Temporal 和对象存储。API 也提供[交互文档](http://127.0.0.1:8000/docs)。

### 启动任务执行进程

在 `backend/` 下为每个常驻命令分别打开终端，使用与 API 相同的配置。

| 进程 | 命令 | 何时用到 |
| --- | --- | --- |
| 规划协调 | `uv run python -m autoeval.planning.planning_worker` | 控制台环境预检和参数规划，默认消费 `preflight,plan` |
| 分发器 | `uv run python -m autoeval.entrypoints.dispatcher` | 将已受理任务的 Outbox 记录投递到 Temporal |
| 测评执行 | `uv run python -m autoeval.entrypoints.worker planning-execution` | 消费统一测评活动，同时监听新版隔离工作流与活动队列 |
| 工作流 | `uv run python -m autoeval.entrypoints.worker workflow` | 消费分配到通用工作流队列的任务，包括历史路径 |
| 状态对账 | `uv run python -m autoeval.entrypoints.reconciler` | 核对在途状态并恢复已有任务 |

需要收集统一输出、导入 Harbor 轨迹或运行独立分析时，按实际路径配置对应角色。真实模型调用、吞吐探测和分析按已授权的目标、样本、尝试次数和预算启用。[后台进程与角色](backend/README.md#后台进程)

## 跑通一次测评

### 精度测评

在「首页」点击「发起精度测评」可直接进入精度控制台。首页的「最近任务」和「最近测评报告」各显示工作空间最近 3 条记录，包含精度与性能测评，点击记录即可查看对应详情。

1. **选定清单。** 在「控制台 → 精度测评」选择已登记的模型服务、执行资源、配置和数据集。全量与 Lite 分别对应完整清单与精简清单。串行与并行控制数据集如何调度，样本并发数单独设置。[统一测评任务](docs/unified-evaluation-tasks.md) · [任务规划](docs/task-planning.md)
2. **预检并提交。** 点击「环境检查」。查看各数据集的资源绑定和检查结果，核对样本范围、并发及预算后提交。任务从“已接收”进入准备或执行时，打开任务详情的“运行概览”查看工具进度。
3. **读报告。** 打开“查看报告”。精度图的横轴是数据集，纵轴是准确率；存在可比基线时，同组并列展示本次测评与基线，并在详情给出百分点差值。合法零分显示为 0%。任务整体执行失败时，如果样本没有可核验结果，可以同时看到“执行失败”和缺测样本。[标准输入与基线规则](docs/standard-inputs.md)
4. **处理需要补跑的样本。** 在任务列表选“续跑测评”，或在详情的目标样本行选“重试此 Case”。需要一次重试多个样本时，可跨页或跨数据集勾选，也可选择本页，点击“批量重试”并核对所选清单。先查看预览里的样本和阻塞原因，确认受理后在同一任务的“执行日志 → 执行轮次”查看分片日志和本轮报告。历史报告仍按原报告 ID 读取。[续跑与单 Case 重试](backend/README.md#续跑与单-case-重试)

在开发或测试环境排查某个样本时，可从任务详情打开对应子作业的「作业目录」，逐级查看工具日志、预测和评分文件。历史作业的现场已清理或挂载无法核验时，页面按归档目录展示该作业已保存的文件。[执行器原始输出说明](docs/unified-evaluation-tasks.md)

### 性能测评

1. 打开「控制台 → 性能测评」（`#console/performance`），选择模型服务和 SSH 执行节点。首次接入可在「管理模型服务 → 新增服务」中选择团队部署的「本地模型服务」或厂商提供的「官方 API」。[模型服务接入](docs/performance-evaluation.md#接入模型服务)
2. 选择「普通推理」填写目标输入长度、最大输出长度、并发数和请求数，或选择「AgentX 轨迹回放」设置 Weka 语料、模式、会话并发档位和每档时长。点击「环境预检」，通过后点击「提交性能测评」。[性能参数与节点准备](docs/performance-evaluation.md)
3. 在「任务管理」按任务 ID 或模型名找回运行记录。报告归档后，从任务详情点击「查看报告」，或在「报告管理」将「任务类型」设为「性能」，查看指标、分位数和原生 CSV。[查找任务与报告](docs/performance-evaluation.md#查找任务与报告)

## 问题排查

| 看到的现象 | 从哪里查起 |
| --- | --- |
| 精度测评的环境检查显示“请求失败” | 查看页面给出的 HTTP 状态码和服务端原因。若提示工具版本不匹配，核对所选 SSH 节点的执行模板、工具 revision，以及 API 和规划 Worker 加载的配置。[SSH 执行模板](backend/README.md) |
| 环境检查已通过，启动吞吐探测时又进行预检 | 数据集临时容器和固定规划容器分别检查。探测只复用有效期内与当前 SSH 资源、规划容器和镜像都匹配的就绪记录。缺少匹配记录时，Worker 先做一次不调用模型的独立预检。预检失败可按探测任务 ID 查 Worker 日志。[任务规划说明](docs/task-planning.md) |
| 页面能打开，任务一直“已接收” | 检查分发器是否投递、目标 Temporal 队列是否有对应 Worker，再看执行资源容量及对账记录。[后端进程](backend/README.md#后台进程) |
| 单 Case 重试无法确认 | 按任务、数据集和样本 ID 核对预览。若旧作业已结束并清理，确认弹窗会提示兼容的资源配置变更和历史请求可能产生的重复费用。仍提示 `resource_changed` 或 `samples_unresolved` 时，核对资源模板、作业状态和样本身份。[续跑受理条件](backend/README.md#续跑与单-case-重试) |
| 报告缺成绩或没有基线差值 | 查看数据集清单范围、评分、当前证据和基线匹配状态，再查对象存储与归档记录。[报告恢复](docs/task-report-recovery.md) · [标准输入](docs/standard-inputs.md) |
| 找不到 Harbor 轨迹或首次访问要求登录 | 核对 Langfuse 导入状态、worker 和私有记录访问权限。公开演示与私有正文记录的区别见[接入说明](docs/langfuse-integration.md)和[演示验收记录](docs/automationbench-langfuse-acceptance-2026-11-17.md)。 |

## 文档导航

- 开发与验证：[贡献指南](AGENTS.md) · [后端说明](backend/README.md) · [浏览器回归](backend/tests/browser_checks/README.md)
- 配置流程：[标准配置与服务器校验重构](docs/standard-config-flow-refactor.md) · [标准输入](docs/standard-inputs.md) · [任务规划](docs/task-planning.md)
- 工具与证据：[AISBench](docs/aisbench-integration.md) · [AutomationBench](docs/automationbench-integration.md) · [统一输出](docs/unified-output-integration.md) · [数据工作台](docs/data-workbench.md)
- 环境与历史：[内网发布](deploy/intranet/README.md) · [持久化与恢复](docs/development-recovery.md) · [早期 README 快照](docs/readme-history-2026-11-17.md)
