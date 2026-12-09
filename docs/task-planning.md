> 2026-11-16 业务语义更新：平台只存在测评任务，一次可包含多个数据集；Planner 仅提供耗时估算及参数建议。控制台、任务列表和详情已统一；下文旧 `/planning/runs` 与执行计划接口仅说明兼容机制，新前端不再调用。以[统一测评任务](./unified-evaluation-tasks.md)为当前产品契约。

# 任务耗时与执行编排

## SSH 资源池入口

在「测评配置 → SSH 资源池」登记节点并验证 SSH 连接。在「控制台 → 精度测评」依次选择模型、配置数据集和样本范围、选择候选 SSH 节点。控制台按数据集显示环境预检结果，用户确认后手动提交测评。从控制台进入资源池时，「返回控制台」保留当前测评表单。

连接验证检查主机指纹、凭据和基础环境。容器工具的版本、固定镜像、挂载与并发容量由部署侧配置，任务预检按所选数据集和节点检查运行环境。


控制台统一提交 GPQA、MMMU-Pro、DeepSWE 和 AutomationBench 测评。GPQA Lite 通过样本范围选择。规划器提供可选的耗时估算和参数建议。需要生成带吞吐、延迟和原生 CSV 的独立报告时，从「性能测评」页签提交普通推理或 AgentX 作业。[性能测评操作指南](performance-evaluation.md)

## 启动与依赖

平台依赖固定 Planner `0ee9abf49a57c5accc62df8900693cdcea88ea9a`，见后端 pyproject.toml 和 uv.lock。不要以修改兄弟仓库代替更新平台锁文件。

先按恢复指南备份、核对数据库和持久化 S3，再执行：

```powershell
cd backend
uv sync --frozen
uv run alembic upgrade head
uv run python -m autoeval.planning.planning_worker
# 另开终端，启动通用执行活动；还需原有 workflow worker 与 dispatcher。
uv run python -m autoeval.entrypoints.worker planning-execution
uv run python -m autoeval.entrypoints.worker workflow
uv run python -m autoeval.entrypoints.dispatcher
```

迁移为 `0027_task_planning`，接续 `0026_run_monitor`。先升级数据库和 worker，再重启 API。现有 .env 不需要覆盖。

每个执行环境（注册的 Docker 容器或 SSH 主机）需要安装：

```sh
python -m pip install 'git+https://github.com/SJTUyh/AutoEval-Task-Planner@0ee9abf49a57c5accc62df8900693cdcea88ea9a'
python -m pip install 'git+https://github.com/SJTUyh/AutoEval-Benchmark-Adaptor@955089ab32ef696c231d628f5ad0d9da28f430c4'
```

执行端通过发行包的 direct_url.json 核对提交号，不能用同名任意版本替代。还需 Git、对应 AISBench/Harbor 依赖及真实数据；Profile 固定工具提交、评分文件路径和校验和。

资源通过工具可用性、数据目录及适用的 Harbor 环境与任务选择检查后，用户可以按所选清单提交，也可以先选 Lite 试跑。运维可用 `AE_VALIDATED_DATASETS` 声明已有小样本验收记录的数据集。缺少声明时，资源预检在对应数据集的 `warnings` 中返回 `dataset_not_validated`，控制台展示提示。预检本身不会调用模型。Harbor 仍需通过 `AE_HARBOR_NETWORK_CAPACITY` 所配置的网络容量检查。`AE_MAX_PROBE_CONCURRENCY` 默认 8，上限由资源预检返回。

预检尊重 Linux cgroup CPU、内存上限，记录可用磁盘、节点启动身份和可用网段，并按所选目标服务、编译配置、Profile 和样本清单绑定快照。返回 Planner/Adaptor 实际与预期提交、各数据集工具提交、数据路径及分项阻塞原因；工具目录与入口、评分文件、数据目录、镜像、挂载、输出目录或 Harbor 网段缺失、不可读或不可用时，相应数据集不可执行。AISBench、Harbor、Adaptor 与评分文件的版本或哈希不同只作为提示，不再单独阻塞。新资源预检会产生新快照，输入或资源变化后旧预检不能用于采纳；采纳和提交要求 5 分钟内的成功预检。

当前通用传输在所选容器/SSH 主机内本地运行 Adaptor；编译器的 execution/container_name 视为外层资源选择元数据，不再启动嵌套容器。复杂 mounts、case_images 等运行参数明确拒绝，不静默忽略。Harbor 自身的 trial 环境由 Harbor 管理。

## 页面流程

1. 保存模型服务和执行资源；在标准输入管理中编译固定版本配置，选择正确目标服务、工具根目录和数据路径。
2. 登记全量/Lite 清单与 Profile。有专属 Profile 的执行配置只展示专属规则覆盖的清单，其余配置展示同一数据集通用规则覆盖的清单。没有匹配规则时，可选清单为空。每个编译配置对应一个数据集，一个父任务最多包含四个不同数据集。
3. 选择配置及清单，执行资源预检，选择已有吞吐曲线或启动探测。
4. 计算当前配置耗时，或搜索更优顺序及并发。检查各数据集的单独耗时、计划内耗时和代表性时间线后采纳；采纳后使用后端返回的执行方案报告刷新预计耗时。
5. 确认范围及真实调用费用后点击“提交测评”。预检仅是环境检查，不创建运行、不调用模型；只有该按钮会创建任务并跳转到“任务管理 → 测评任务详情”，编排视图仅保留编排记录。修改目标、资源、配置、范围或调度参数会清除旧计划与采纳状态。

### 控制台数据集配置与标准版本

勾选数据集并选择服务器后，控制台自动使用最新导入的标准 revision 生成或复用执行配置，逐行显示结果并自动选中成功行。选中服务器后，编译使用该服务器登记的镜像源码目录与数据集挂载路径；未选服务器时，沿用从已登记资源推导的行为。「重新生成全部」用于把所有已启用数据集批量切换到最新标准，不是正常流程的必需步骤。

「执行配置」下拉按当前模型服务列出标准仓中该数据集在多个 revision/tag 下的配置。可只改选某一行、只重新编译该数据集，其余行保持原配置。模型在标准仓没有对应数据集配置时，下拉提示“该模型在标准仓没有此数据集配置”。

探测默认档位 1、2、4、8，每档至少 max(档位, 2) 个请求，输入及最大输出均为 512 token。预算包含一次整档非流式回退，默认最多 32 次请求、16,384 个输出 token。禁用自动 HTTP 重试，拒绝重定向，保持 TLS 校验。探测在实际执行环境发起，密钥仅通过运行时受保护文件注入并在结束/取消时删除。失败仅保存白名单原因码，区分超时、协议不兼容、鉴权失败、限流、连接失败和取消，不持久化上游异常文本。

标准锁重新校验：推荐并发与锁冲突时采纳失败，用户需选择合法配置。平台控制数据集并发，每个隔离子任务中 max_num_workers=1，工具控制 batch_size 或 n_concurrent_trials。

### SSH 主机与数据集执行容器

控制台默认串行执行。在「执行策略 → 数据集之间」切换为「并行执行」时，「同时运行的数据集上限」会填入当前选中的数据集数。例如，勾选四个数据集后切换为并行，该值为 4，也可以手动调低。主机容量足够时，四个子任务可以同时运行；容量不足的子任务排队等候。每个数据集内部同时运行的样本数在该数据集的策略中单独设置。

候选 SSH 主机可以承载多个数据集。正式任务按“测评任务 × 数据集”分配容器，绑定所选工具版本、镜像和只读挂载。预检使用临时容器。每个子任务取得容量租约后新建自己的容器，在其中执行本次选中的全部样本。再次新建相同配置的测评会获得新的子任务和容器。Harbor trial 的资源随所属子任务回收。

控制台在预检后显示匹配主机、工具版本和计划容器数。任务详情显示实际容器短 ID、样本进度和回收状态。创建回执丢失时按子任务身份查回；工具提交结果未知时保留租约并查证。新测评使用 `POST /api/autoeval/v1/evaluation-tasks` 或已有规划提交入口。旧试点提交接口仅回读匹配的历史幂等请求。

恢复轮询时，如果远端作业已返回 `cleaned`，或在原节点按任务容器名和已登记的容器 ID 均确认容器消失，子任务按已有取消请求记为取消，否则记为失败。清理流程确认完成后归还容量。SSH 暂时不可用、容器身份不符或作业状态未知时，Worker 继续按原身份查证。

### 统一 AISBench 镜像与节点挂载

在 `AE_PLANNING_CONTAINER_CONFIG` 中为试点节点增加 `datasets` 后，该节点启用统一执行模式。API 和各 Worker 须读取同一份完整配置。以下为字段示意，部署时填入实际 ID 和完整提交号，并保留节点原有的固定规划容器与执行模板。

```json
{
  "aisbench_runtime": {
    "version": "pilot-1",
    "image_id": "sha256:<64 位镜像 ID>",
    "aisbench_revision": "<40 位 AISBench 提交号>",
    "harbor_revision": "<40 位 Harbor 提交号>",
    "adaptor_revision": "db6bf10c61d28d37da32b1b122ba2c216bc8c3b7",
    "tool_root": "/benchmark"
  },
  "<主节点 UUID>": {
    "display_name": "测评机 01",
    "legacy_ids": [],
    "datasets": {
      "GPQA": [{"source": "/srv/data/gpqa", "target": "/benchmark/ais_bench/datasets/gpqa"}],
      "MMMU-Pro": [{"source": "/srv/data/mmmu-pro", "target": "/benchmark/ais_bench/datasets/mmmu_pro"}],
      "DeepSWE": [{"source": "/srv/data/deepswe/tasks", "target": "/data/deep-swe/tasks"}],
      "AutomationBench": [{"source": "/srv/data/automation/tasks", "target": "/data/automation/tasks"}]
    },
    "harbor": {
      "private_docker": true,
      "rootless_docker_helper": "/opt/autoeval/bin/rootless-docker",
      "shared_trial_workdir": true,
      "offline_case_images": true,
      "environment": {"AE_HARBOR_NETWORK_CAPACITY": "16"}
    }
  }
}
```

1. 在 `backend/` 运行 `uv run python scripts/review_ssh_nodes.py` 生成只读核对清单。逐项核对地址、端口、账号、指纹、认证方式、工作目录、执行模板和已绑定快照。确认登录权限与数据访问等价后，将旧 UUID 填入主节点的 `legacy_ids`。同址不同账号分开登记。旧记录保留在数据库中，`display_name` 可以独立修改。
2. 运维按数据集填写挂载。一个数据集可以登记多个只读目录；容器目标路径须与编译配置对应。用户在资源池展开节点可以查看路径及最近一次对应镜像和挂载的成功预检时间。源目录调整后，在控制台重新预检。当前执行资格仍按任务、配置、清单和有效期核验。
3. 新版页面请求 `GET /api/autoeval/v1/ssh-resources?nodes=true` 获取节点视图。旧列表和旧快照仍使用原始资源 ID。节点登记使用 `POST /api/autoeval/v1/ssh-resources?node=true`，同一登录环境重复登记返回 409。业务提交仍携带 `resource_ids`，预检、派发与恢复沿用已冻结的节点 UUID。
4. 切换前分别预检四个数据集，验证固定镜像、所选数据、评分文件与完整工具提交，再运行一个无模型的离线 Harbor trial。GPQA 和 MMMU-Pro 使用 `llm_accuracy`，DeepSWE 和 AutomationBench 使用 `harbor_agent`。镜像中 AISBench 启动 Harbor，trial 使用该节点独立的 Docker 环境。
5. 升级时使用新版本名。需要让旧统一镜像任务在原环境续跑时，在顶层 `retained_aisbench` 下以旧版本名为键保存那一版的 `aisbench_runtime` 和相应节点登记，并保留旧镜像及挂载。历史任务只使用与冻结模板一致的环境。旧格式任务通过节点原有 `executors` 核验。

控制台在选择主机和数据集后调用 `POST /api/autoeval/v1/planning/resources/preview`。该接口只读取已登记的配置，返回各数据集的匹配节点、模式、固定镜像、挂载和缺项。环境预检另行连接 SSH，预检通过时间对应实际检查。

#### 2026-11-28 统一镜像试点

在已登记的 SSH 主机上使用候选镜像 `sha256:fd75eb0ed6eb0f272c6e5275ec7c222b567807da56bdcd5cdc71f441e7b1314a`。对四个数据集分别创建临时执行容器，逐项检查后回收。其 `/benchmark` 的 AISBench 提交为 `e968d1bd`。本次四项完整预检均未通过。

| 数据集 | 现场核对结果 |
| --- | --- |
| GPQA | 已登记配置要求 `525ed177` 或 `698ff2d1`。现有精度模板还需要登记独立的宿主机数据挂载。 |
| MMMU-Pro | 已登记配置要求 `031a7931` 或 `698ff2d1`。候选镜像的评分文件与 `031a7931` 配置锁定的摘要不同。 |
| DeepSWE | 有一组配置的 AISBench 提交和评分文件匹配，但候选镜像的 Agent 环境未通过完整预检和离线 trial。 |
| AutomationBench | 已登记配置要求 `698ff2d1`，与候选镜像的提交不同。 |

在同一节点另测已有 Agent 镜像 `sha256:a7ce5417c0846940367fc0659d45de796db8e5849cb88dcc625a3d0b72ea23f1`。其 AISBench 提交 `698ff2d1` 和评分文件匹配四个数据集各一组已登记配置。GPQA 和 MMMU-Pro 缺少按数据集登记的只读源目录。DeepSWE 和 AutomationBench 分别使用自己的实际挂载，各启用一个临时容器，均返回 `harbor_revision_mismatch`。任务解释器加载了 Harbor，但可核验的源码或安装信息无法证明锁定的 `f59cb890`，两个容器均已回收。

在这只 Agent 镜像中，AISBench 调用 Harbor，Harbor 在该试验的私有 Docker 环境中运行一条离线合成任务。结果文件记录奖励 1.0，汇总为 1 项正确、0 项异常，执行环境已回收，模型调用为 0。统一镜像发布仍须补齐精度数据挂载、提供与实际加载代码对应的 Harbor 版本证据，并在同一候选镜像上通过四项完整预检及离线 trial。

现场三条可见旧记录的地址、账号和指纹相同，其中一条使用独立工作目录。此次以临时映射核对了节点列表归并及旧配置预览，部署中的旧 ID、工作目录和默认镜像继续按原配置生效。

以上为 2026-11-28 的历史记录。按当前规则，记录中的版本与评分文件摘要差异（如 `harbor_revision_mismatch`）改为提示，不再单独阻塞；现场数据与当时结论保持原样。

### 查看预检进度与复用记录

旧模式下，资源池和控制台按 SSH 地址、端口、账号、指纹及认证方式归组。一个登录环境有多项旧配置时，节点显示为 `账号@地址:端口`。在资源池展开「执行配置」可查看旧名称、各自的工作目录和连接验证结果。控制台勾选一次主机即可使用其配置，按数据集匹配执行所需的原始资源 ID。已明确登记的统一节点使用运维别名。

在准确率和性能测评的「环境检查」中可分别查看排队和检查耗时。准确率测评的「环境检查记录」还会列出容器准备、工具与数据校验、回收和检查结果。查看详情可核对预检容器 ID、原始检查时间和来源作业。历史记录缺少领取时间时以已有的 started 事件为准。

同一 SSH 主机默认允许两项独立容器预检同时运行。例如 Full 和 Lite 可以各占一个名额；第三项会显示等待主机名额及占用数。不同资源绑定使用相同 SSH 主机指纹时共享名额。相同输入可等待已有检查完成并复用证据。旧版共享执行环境仍串行检查。一个预检含多个数据集时，按数据集顺序分别领取当前主机的名额。

页面显示「未检测到预检 Worker」时，核对规划 Worker 是否连接 API 所用数据库，并在 `AE_PLANNING_JOB_KINDS` 中启用了 `preflight`。心跳每 5 秒更新一次，超过 15 秒未更新会提示离线。显示「等待清理确认」时，先恢复到该 SSH 节点的连接，让 Worker 按原作业身份核对并回收临时容器。等待期间会保留其主机名额。

存在阻塞时，「查看环境检查详情」按数据集说明检查了什么、实际值和处理建议，例如工具根目录路径、AISBench 入口、评分文件、数据路径、执行镜像、挂载与输出目录。阻塞说明只用于预检诊断，不改变冻结快照格式，也不写入冻结产物。

点击「重新检查」时，Worker 按数据集查找已通过且已回收容器的证据。SSH 绑定、镜像、挂载、工具和冻结输入相同，且距离原始检查不足五分钟，就会显示「复用已通过记录」。其余数据集重新执行环境检查。复用保留原始时间，整组预检的有效期取各数据集中最早的到期时间。并发等待同一项检查的请求也会收到其阻塞或失败结果；排除原因后再次提交会发起新检查。

有效期内，调整数据集顺序、串并行方式或样本并发会保留环境检查结果。有吞吐曲线时，控制台按新策略更新估算。提交时后端按最终参数校验配置和资源容量。更换模型、候选 SSH 资源、数据集、执行配置或样本清单会触发环境检查；证据到期后，页面提示重新检查，继续调整策略也会触发检查。

## 接口

前缀 `/api/autoeval/v1/planning`，沿用 `{data, request_id}` 响应包装。

| 方法与路径 | 用途 |
| --- | --- |
| GET /options | 编译版本、已绑定清单、吞吐曲线 |
| POST /resources/preflight | 按 PlanInput 异步检查所选配置的资源、工具版本和数据路径 |
| POST /probes | 显式真实吞吐探测，可传 Idempotency-Key 避免重复启动 |
| GET /probes/{id} | 查询预检、探测或规划作业。预检的 started_at 为首次领取时间，queue 包含等待原因、主机占用数和上限；未知值可为空。 |
| POST /probes/{id}/cancel | 请求取消后台作业 |
| POST /throughput-profiles | 导入曲线，绑定目标与执行资源，丢弃请求头/请求体元数据 |
| POST /plans、GET /plans/{id} | 异步规划及查询 |
| POST /plans/{id}/apply | 传 input_sha256，生成不可变 execution_plan_id 并返回刷新后的报告，不启动执行 |
| POST /runs?execution_plan_id=… | 提交已采纳方案；Idempotency-Key 必填 |
| POST /runs | 按当前配置手工提交，无曲线时也允许，但仍须通过执行预检 |
| GET /runs、GET /runs/{id} | 分页运行列表、子任务实际耗时及归档报告 |
| POST /runs/{id}/cancel | 取消父任务和全部未结束子任务 |

规划提交的测评同时出现在任务管理接口 `GET /api/autoeval/v1/runs` 与 `GET /api/autoeval/v1/runs/{id}` 中，详情返回冻结快照的样本数、运行状态、事件与报告入口；编排视图的 `/planning/runs` 保持不变。

PlanInput：target_id、resource_id、resource_kind（customer_ssh）、候选资源配置列表 resource_ids、可选 throughput_profile_id、tasks（task_id/compilation_id/manifest_id/dataset）、dataset_concurrency、recommend、runs、seed。模拟默认 100 次、吞吐抖动 0.10、种子 20261111。数据集范围及 attempts 来自编译配置与冻结清单。

## 证据、恢复与口径

- Planner SQLite 每次从真实归档 case 重建为独占临时工作文件，作业结束即删除；它不是持久化历史库，也不新增数据库服务或数据库表。权威历史仍位于 PostgreSQL 与现有对象存储，上游 run/case/attempt 键实现幂等。模拟结果不进入真实历史。缺失 token 不补零；DeepSWE 缺少非 LLM overhead 时降低置信度。
- 连续 accuracy 范围可映射到工具 dataset_test_range；不连续 Lite 明确拒绝。Harbor 按 task_names/exclude_task_names/n_tasks 选择，再按 n_attempts 估算。
- 作业输入、规划、原始统一输出、归一化证据和最终报告归档到 S3；数据库保存运行索引及查询投影。原始工具数据集/case 标识在归档原文中保留，消费时显式映射到冻结清单。
- 总预计耗时为 p50，并展示 p10–p90。时间线是最接近 p50 的代表性仿真，终点单列；不能累加数据集时长代替总时长。
- 实际耗时是平台观测到的子任务执行起止，包含提交、轮询与结果回收开销；父任务总耗时使用最早子任务开始至最晚结束。未知值保留空。
- DeepSWE 和 AutomationBench 共用 Harbor 容量规则，默认按每个并发 trial 预留 1 GiB 磁盘。`override_storage_mb` 可调高预算。
- 节点共享容量租约预留 20%，并校验 CPU/内存/磁盘/网段；远程提交意图先持久化。提交响应不确定时只查证，不重新提交，容量租约保留。
- 子任务失败后继续其他独立任务，保留部分结果，父任务最终失败；不会转换为 Release 批准。新版任务有独立详情和报告投影，不写入旧 GPQA 报告/榜单。
- 每个子任务登记 MonitorBinding 身份。新路径目前未自动轮询工具 HTTP monitor；显示平台作业状态与实际时长，不以监控状态推断评分。独立的现有监控路径保持原状。

## 本次验证与尚未覆盖

本轮默认后端全量 `uv run pytest -q` 为 **240 passed、101 skipped**；跳过项需要显式基础设施或浏览器条件，不计为通过。规划、预检和本地人工 HTTP 探测专项为 **18 passed、1 skipped**，覆盖样本范围、别名、attempts、预检选择身份、工具版本与数据路径、固定参数估算、标准锁、未知 token，以及 SSE、非流式回退、usage 缺失、鉴权、限流、超时和协议不兼容，无真实模型调用。

设置 `AE_INFRA_TEST=1` 后，真实 PostgreSQL 和持久化 S3 配合**人工模拟输出**的编排专项为 **8 passed**，覆盖三数据集串行/并行、部分失败、容量租约、取消、恢复不重发及运行中探测取消。设置 `AE_PLANNING_DOCKER_TEST=1` 后，真实 Docker 无模型预检 **1 passed**。当前容器内固定 Planner/Adaptor 的实际提交均为空，`execution_ready=false`，阻塞原因为 `planner_revision_mismatch`、`adaptor_revision_mismatch`、`no_supported_datasets`。

以上为历史验证记录。按 2026-12 的规则，Planner/Adaptor/工具版本不一致不再单独阻塞，改为能力检查与 `warnings`；`no_supported_datasets` 仍表示没有任何数据集通过可执行检查。

浏览器使用本机 Chrome 和全部拦截的人工 API，规划页面专项 **1 passed**，验证预检版本/路径展示、采纳后报告刷新及输入修改后失效；截图不代表真实测评。通过现有 Playwright Node 运行时直接执行 TypeScript `--noEmit` 与 Vite 生产构建均通过。本轮涉及文件 Ruff 通过；全仓 Ruff 另有 5 个本轮未修改的监控与自定义参数文件问题，因此不记为全仓 Ruff 通过。

尚未验收：三个数据集实际远程执行及评分、真实模型吞吐、SSH 通用 Adaptor 路径、Harbor 取消后的外部容器回收，以及工具 HTTP monitor 自动轮询。真实执行入口保持未就绪。补齐这些条件后再逐个声明已验证数据集，不以本轮测试结果宣称全量真实端到端已完成。

## 真实环境验收记录（2026-11-12，179.214.2.3）

授权范围：SSH 主机 `179.214.2.3`（`chenluwen`），DeepSeek 官方目标 `deepseek-flash`（模型版本 `v4.1-flash-1017`），本轮仅小样本；DeepSWE 按用户选择跳过，不计为通过。

已登记与固定：

- 模型/目标：模型资产 `e17e2a63-b2b3-4e1d-b24e-f7f7b95c4fb1`，目标 `9e3e54a2-b7d8-46d4-94f4-4171d4758167`。
- 执行资源：SSH 绑定 `51278e81-b71b-4425-b89f-fd90ce287402`，容器 `autoeval-planning`，AISBench `698ff2d1e027c07df37bdd158b62aace2a41ae3b`，Planner `0ee9abf49a57c5accc62df8900693cdcea88ea9a`，Adaptor `955089ab32ef696c231d628f5ad0d9da28f430c4`。
- GPQA 全量清单 `cc6d02ae-78f3-42dc-88a0-927550484707`（198 样本，CSV SHA-256 `41d1213c…fcd305`）；Profile `ed06387b-ed90-470a-8b40-1bc22a6650fc`（评分文件 `ais_bench/benchmark/datasets/gpqa.py`，SHA-256 `ae9d787f…a5bc75`）；最终编译 `14eb1260-e996-461b-b02e-3a38a42cf504`（`platform.v2`，`dump_eval_details=true`），`input_ready=true`。
- MMMU-Pro 全量清单 `07a16ded-d022-4f94-a416-f5c27bbf78e5`（1730 样本，OpenCompass/VLMEval `MMMU_Pro_10c.tsv`，SHA-256 `360e0f93…c907f`，140919931 字节）；Profile `87732c58-dfc0-457f-b08b-b275feddc7e8`（`ais_bench/benchmark/datasets/mmmu_pro.py`，SHA-256 `d8e9ab2d…3992f6`）；编译 `cba8cfa8-c8a2-4af5-86cd-4333d020935e`，`input_ready=true`。数据放在挂载目录并以符号链接暴露到 `/benchmark/ais_bench/datasets/mmmu_pro`。

通过项：

- 资源预检（作业 `13c290a8-07f9-49da-8192-92f2f97189e6`）：`execution_ready=true`，`supported_datasets=[GPQA, MMMU-Pro]`，两项工具版本与评分文件校验通过；节点 72 核、可用内存约 727 GiB、磁盘约 3.2 TiB。
- 真实吞吐探测（作业 `03447e35-db99-4b38-981c-e169e458bace`，曲线 `66ba9de7-8b86-4798-b92c-f318f62d1566`）：并发 1/2，8 次请求，错误率 0；TTFT 0.80/0.73 s，decode 208.8/342.7 tok/s，峰值 prefill 638.6 tok/s。仅覆盖该次 512 输入/128 输出预算，不外推其他上下文长度。
- **GPQA 真实小样本通过**：运行 `b55ededb-3156-4499-876e-9c82210fee7c`（执行方案 `24272099-4014-4993-8cc8-bd2203955306`）状态 `completed`，子任务 `succeeded`，`validity=complete`、1/1 样本已评分、`upstream_total_score=1.0`，输入/输出 token 164/601，子任务实际耗时 131.3 s，结果已归档。显式 `dump_eval_details=true` 使 AISBench 逐样本 `correct` 可被 Adaptor 映射为 case score，是 `validity=complete` 的必要条件。
- 规划、采纳、提交、轮询、终态归档链路在真实 SSH 资源上贯通；失败子任务不会中断其他子任务，父任务按子任务终态汇总。

阻塞项（未通过）：

- **MMMU-Pro 仍被阻塞**：子任务 `660dce18-5257-4190-9fba-309beddaa44c` 在 warmup 阶段收到 HTTP 400，AISBench 报 `TINFER-RUNTIME-001`，`case_count=0`。原因：标准输入锁定 `model_type=vllm_api_general_chat`，该模型配置把 MMMU 本地图片路径作为 `image_url` 直接发给服务；DeepSeek 官方 API 只接受可访问的 http(s) 或 data URL，本地路径无效。平台不能覆盖标准锁定的模型类型，因此该数据集在本固定组合下不可执行。对比：平台原生 GPQA Lite 路径已有“本地图片转内联 data URL”的桥接，Adaptor 路径没有。已提上游 issue：https://github.com/SJTUyh/AutoEval-Standard/issues/1 ，文档 PR：https://github.com/SJTUyh/AutoEval-Standard/pull/2 。
- **耗时估算偏差**：GPQA 实测 131.3 s，采纳方案估计 p50 仅 3.8 s。历史 case 只记录推理段 `duration_sec≈4.3 s`，未包含 AISBench 启动、数据加载、评估与结果收集约 127 s 的非 LLM 开销；当前估算模型对 accuracy 路径没有工具开销项，需在后续版本引入子任务实际开销或工具基线。该偏差不改变“估算与实测分开呈现”的口径，但说明当前估计不可用于容量承诺。

本轮应用的容器内兼容补丁（用户批准的最小改动，未改评分与提示）：

- `ais_bench/benchmark/cli/config_manager.py`：在 `_dump_and_reload_config()` 落盘前剔除 `types.ModuleType` 类型的配置键。原因：Adaptor `955089ab…` 生成的入口配置同时使用 `with read_base()` 与顶层 `import copy`，mmengine 惰性导入把 `copy` 当作配置变量，落盘为 `copy=<module 'copy' …>` 后重载报 `TMAN-CFG-001`。原文件 SHA-256 `c0ceec7a…2718ce`，补丁后 `6e996609…957f`，备份 `~/.autoeval/…` 外的 `/home/chenluwen/autoeval-data/patches/config_manager.py.orig-698ff2d1`（备份目录在挂载盘）。上游 issue：https://github.com/SJTUyh/AutoEval-Benchmark-Adaptor/issues/1 ，修复 PR：https://github.com/SJTUyh/AutoEval-Benchmark-Adaptor/pull/2 。
- `/benchmark` 目录对执行用户（uid 1008）开放写权限，用于 AISBench 运行期创建/清理 `tmp/`；`/benchmark/ais_bench/datasets/mmmu_pro` 指向挂载数据目录。上述均为环境状态，容器重建后需重放；工具 Git HEAD 与评分文件未改动。

本轮同时修复的平台缺陷（均有实际复现与回归）：

- `job_runtime.py` 使用 `Path.open(opener=…)`，SSH 受控作业提交必现 `TypeError`；改为 `os.open` + `os.fdopen` 保持 `O_EXCL` 与 `0600`，补充 Linux 条件回归用例（Windows 默认跳过）。
- `planning_engine.calculate()` 调用 `profile_from_rows` 少传 `source_runs`，一旦选中样本存在真实历史就必现 `TypeError`；已按历史观测补齐来源运行并新增回归用例。修复前含历史样本的规划作业会直接失败。
- 容器包装解释器补齐 `AE_JOB_ROOT` 透传、按宿主机 uid 1008 运行、容器内用户与 `git safe.directory`；`AE_VALIDATED_DATASETS=GPQA,MMMU-Pro` 为运维声明，不作为验收结论。

未覆盖：MMMU-Pro 真实评分与归档、DeepSWE（本轮跳过）、Harbor 取消回收、工具 HTTP monitor 自动轮询；MMMU-Pro 需要在 Adaptor 增加本地图片内联转换或改用支持多模态的固定模型配置后重测。


## 2026-11-13 服务器容器对接

客户 SSH 资源必须通过服务端 `AE_PLANNING_CONTAINER_CONFIG` 指向受保护 JSON：键为资源 UUID，值为 `{container_id, image_id}`，两个值都为完整 Docker 身份；缺少绑定拒绝执行，不回退 SSH 宿主机。开发本机配置为 `.secrets/planning-containers.json`，禁止提交凭据或受保护文件。

平台 `python -m autoeval.planning.planning_worker` 只承担持久化协调，计算与探测通过固定指纹 SSH 调用 docker exec，在指定已存在容器中运行。独立部署目录 `/tmp/autoeval-planning-runtime/<sha256>` 包含作业控制、计算模块、同源参数校验和固定提交 Planner 包及版本元数据；部署逐文件校验回读，不替换共享 AISBench。单作业使用独立 UUID、进程身份与追加式结果；不确定提交只查询，不盲目重发。规划结果归档后按所有权清理，取消使用原作业进程组。

默认 `AE_PLANNING_JOB_KINDS=preflight,plan`，不会消费历史待执行探测。确认逐条遗留任务与预算后才能显式启用 probe；禁用不等于取消，历史记录保持不变。Docker 本地适配路径仍保留兼容，客户 SSH 路径强制选择绑定容器。

控制台的耗时估算和优化建议都进入 `plan` 队列。若拆分专用 Worker，也要保留消费 `plan` 的进程。每个规划 Worker 可并行处理四项预检，另有一条执行通道供已启用的规划或吞吐探测使用。纯 `plan` Worker 每进程一次处理一条规划作业。预检证据过期后需重新检查，再使用已有吞吐曲线估算。

升级前备份目标数据库，暂停接收新预检并排空旧版规划 Worker，执行 `alembic upgrade head`（本功能迁移为 `0052_preflight_slots`），再启动新版 API 和 Worker 并恢复入口。API 和所有规划 Worker 统一设置 `AE_PREFLIGHT_HOST_CONCURRENCY`，默认 2；设为 1 可回退到同机串行。降低上限时保留已领取的名额，新预检会等到占用数低于新上限再启动。

验证：在现有服务器 LLM 容器中完成固定版本预检与人工输入的离线规划，作业 `f3d3c192-bb99-4e03-a145-e74440918624` 成功、结果读回及清理完成；证据位于开发目录 `.screenshots/remote-planner-no-model-validation.json`。使用人工吞吐数据，没有模型请求，不作为真实吞吐精度或全量测评验收。容器共享 AISBench 的适配器包版本仍需按实际预检结果独立确认。


## 探测进度

容器独立作业目录的 progress.json 记录 job_id、阶段、当前并发档位、完成/总档位、工具观测时间和耗时，不包含请求正文或凭据。平台按原作业键经SSH读取，校验归属后保存最新投影；采集失败不重发模型请求。终态进度随曲线结果保留，原作业清理不影响数据库投影。前端沿用现有轮询，在探测区域显示任务ID、档位进度和累计耗时；未知进度不估算百分比，历史无数据不补造。后端查询新增created_at/updated_at兼容字段。

无网络进度边界测试及浏览器人工接口测试通过。未新增真实模型调用。部署需重新加载API和planning_worker，新任务安装包含进度钩子的内容哈希运行副本；不可为演示进度重跑已完成的真实探测。默认不消费probe的保护策略保持不变。


## 默认直接测评，不要求探测

控制台默认按当前配置执行。没有吞吐曲线或估时结果时仍可在必要预检和范围确认后提交。计算时长、主动探测和采纳优化方案都是独立可选操作；已有估时结果不强迫采纳，不因提交测评自动取消另一个探测。

未选择 execution_plan_id 时，后台将 recommend=false、throughput_profile_id=null 固定到执行输入，按原配置及样本范围保存快照，estimate=null、execution_mode=direct；不调用 Planner 估算、不填造时长。标准锁定字段、目标合法性、资源能力、唯一并行拥有者及有效预检仍检查。max_num_workers 不为1时明确拒绝，要求修正配置，避免悄悄重写参数。执行环境就绪不再以 Planner 包安装状态为必要条件；规划与探测仍各自验证 Planner 身份。

### 2026-11-21 R13 首次容器创建修复

本机服务沿用了旧版固定容器绑定，节点缺少 `executors` 模板。已备份受保护配置，
为 GPQA 和 MMMU-Pro 对应节点登记版本匹配的镜像模板。GPQA 全量清单的真实 SSH
预检 `be9d0eb3-cffb-48a9-87d3-25986c95baa9` 返回 `execution_ready=true`。
远端 Docker 事件确认新容器 `040b34fe8f15` 经历 create、start、destroy，回收后该预检归属下
容器数为 0。本轮预检未启动测评或调用模型。其余工具需分别核对各自模板和执行能力。

DeepSWE 已匹配 Harbor `698ff2d1e027` 模板并自动创建独立容器。预检
`07eb14a5-0570-4231-bdbf-344680f5434e` 返回 `harbor_private_daemon_unavailable`。
在相同节点复现后，日志显示容器内 Docker 创建 `docker0` 网桥时被拒绝。节点现存的
Rootless Docker 实例已通过内部网络创建、镜像导入和定向回收检查。仍需验证每个子任务
拥有独立的 Rootless Docker 实例，以及进程中断后的回收。上述检查没有触发模型请求。

后续使用节点现有 Rootless Docker 实例离线加载 Python 镜像，启动无网络容器并确认 Python
命令正常返回。另使用独立数据目录和套接字启动了一只新的 Rootless Docker 守护进程，
创建和删除内部网络后确认进程退出。平台尚未接管该进程的启动、恢复和清理。

新 Harbor 镜像为既有解释器路径提供入口，调用镜像内已安装 Harbor 的 Python。
使用 DeepSWE 全量清单和现有 Rootless Docker 套接字，在临时容器中执行平台预检代码，
返回 `execution_ready=true`、空阻塞列表及小样本验收提示，随后确认容器回收。
这次验证使用独立诊断入口，控制台仍需接入按子任务启动和回收的守护进程。

另为单次诊断分配新目录、私有套接字和独立 Rootless Docker 数据目录，完成相同的
DeepSWE 全量预检，结果为 `execution_ready=true` 和空阻塞列表。已确认外层容器回收
和新守护进程停止。该诊断未覆盖 Worker 重启恢复、两个子任务并发或正式评分归档。

平台已部署节点端 Rootless Docker 程序。正式 SSH 预检
`ac044ed6-8f2f-474c-8c94-a5a724dacb7b` 中，DeepSWE 全量清单返回
`execution_ready=true`，回收后无对应容器或守护进程登记。四数据集联合预检
`b8c1c943-7eb9-49f4-9d4e-d8b587ac51ae` 中，GPQA、DeepSWE、AutomationBench
通过，MMMU-Pro 返回 `tool_identity_mismatch`。两次预检均未调用模型。

随后将 MMMU-Pro 模板改绑至包含 AISBench `031a793`、锁定评分文件及适配器
`955089a` 的镜像。四项全量联合预检 `0e94597a-0755-4503-956a-1241973c993e`
返回 `execution_ready=true`，四项阻塞列表均为空。DeepSWE 仅显示首次试跑提示。
未提交真实测评，模型调用为 0 次。

### 执行配置列表

在精度测评中选择模型服务后，打开「数据集与样本范围」旁的「执行配置列表」。列表按当前服务列出可用配置，配置标识可区分同名方案。查看详情可核对目录、默认并发、工具版本和样本清单。重命名只更新显示名称。复制并修改会保存独立配置，沿用标准锁定字段与源配置的清单约束；原配置及已提交任务的快照保持原值。新增执行配置沿用标准输入登记、编译和校验流程。

吞吐探测仅复用有效期内、同一 SSH 资源和同一固定规划容器及镜像的就绪记录。只有数据集临时容器的检查记录或旧记录缺少容器身份时，Worker 会执行一次独立环境预检。独立预检使用空任务列表，不调用模型；失败时可凭探测任务 ID 在 Worker 日志中查看异常类型和失败阶段。
