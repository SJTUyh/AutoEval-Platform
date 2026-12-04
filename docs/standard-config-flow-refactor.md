# 标准配置与服务器校验重构（2026-12）

## 背景

此前控制台在配置完被测对象后，用户还要单独“生成执行配置”，并且环境预检要求 AISBench、Harbor、Adaptor、评分文件的提交/哈希与标准记录完全一致，否则直接阻塞。实际部署中，服务器上已经存在可运行的工具环境，却因为版本号不同而无法执行。

本次重构把用户流程收敛为：

1. 配置被测对象（模型服务）。
2. 勾选数据集并选择服务器，平台自动使用最新标准版本生成或复用执行配置。
3. 由平台判断当前服务器能否执行这套配置。

约束：不新增数据库迁移，不改变 `planned-run.v1` 冻结快照和 `StandardInputCompilation.payload` 的字段定义，不改变控制台布局和样式。

## 控制台行为

### 自动生成配置

- 目标服务、数据集和服务器确定后，平台自动使用**最新导入**的标准 revision（按导入时间，不按 Tag 名称排序）生成或复用执行配置，不需要用户额外点击。
- 「重新生成全部」仅用于把所有已启用数据集批量刷新到最新标准，不是正常流程的必需步骤。
- 最新 revision 缺少某个数据集时，只阻塞该数据集，不借用旧 revision 冒充最新。
- 编译成功后自动选中唯一全量清单；存在多个清单时仍由用户在“样本范围”下拉选择。

### 单个数据集切换标准版本

- “执行配置”下拉按当前模型服务列出标准仓中该数据集在多个 revision/tag 下的配置。
- 单个数据集改选其他版本时，平台自动只对该数据集重新编译，其余数据集保持原选择。
- 没有匹配配置时提示“该模型在标准仓没有此数据集配置”，保留“配置标准”入口。

### 服务器决定执行路径

- 已选择服务器时，编译使用该服务器登记的镜像源码目录和数据集挂载目标。
- 标准锁定的 `ais_bench_root`、`datasets_dir`、`path`、`execution` 与服务器值不同时，以服务器值为准，并在现有 `overrides` / `field_sources` 中记录；对应键从 `locked_fields` 移除。
- 自动解析时优先使用最新的 Docker 执行快照；历史 local 或其他执行模式不参与自动选择，需要时在配置详情手动选择。
- 已登记目标在提交、预检和执行时自动使用自身主机作为有效 allow_hosts；`AE_ALLOWED_MODEL_HOSTS` 只限制官方 API 注册，不再要求每个被测 IP 预先加入。
- 未选择服务器时，保持原有从已登记资源/历史绑定推导路径的行为。
- 其他标准锁定字段、`model_overrides`、`extra_cli_args`、端点、容器名和凭据注入仍不可覆盖。

## 预检与执行

### 只判断“能否执行”

以下情况仍然阻塞：

- 服务器不可达、执行镜像不存在。
- 工具根目录缺失，AISBench 入口无法导入。
- 评分文件缺失或不可读。
- 数据路径不存在、不可读，或数据集切片无法解析。
- 输出目录不可写、容器/挂载身份不符。
- Harbor 不可导入、任务选择失败、网络容量不足、私有 Docker 不可用。

以下情况只记录提示，不再阻塞：

- AISBench `git HEAD` 与配置记录不同。
- Harbor 实际提交与配置记录不同。
- Adaptor 安装提交与配置记录不同。
- 评分文件 SHA-256 与记录不同。

预检结果中的 `tool_revision` 记录实际版本；`warnings` 包含 `tool_version_differs`、`harbor_version_differs`、`scorer_hash_differs` 等提示。冻结快照仍保留预期版本，便于审计。

### 执行模板按 family 回退

模板查找顺序为：

1. `family@完整revision`
2. `family` 默认模板
3. 同 family 的任意 `family@*` 模板

旧配置在服务器升级后仍可使用已有模板；镜像 ID、挂载、路径和容器身份检查保持不变。DeepSWE host socket 模板也不再要求 revision 完全相等。

### 阻塞说明

每条阻塞附带只读详情：

```json
{
  "code": "dataset_path_unavailable",
  "title": "数据目录不可用",
  "detail": "数据集 GPQA 的目录不存在或不可访问：/data/gpqa",
  "action": "确认目录已挂载到执行环境并具备读取权限后重新预检。"
}
```

详情只存在于预检作业结果和控制台“查看环境检查详情”中；写入 `PlanningArtifact(kind="resource")` 和最终冻结快照前会递归删除 `blocking_details`，不改变快照字段集合。

## API 变化

- 新增只读 `GET /api/autoeval/v1/planning/standard-configs?target_id=...&dataset=...`，返回标准仓各 revision 的可用配置。
- `POST /api/autoeval/v1/planning/batch-configure` 新增可选 `input_ids`（数据集 → 标准输入 ID），用于单数据集精确重编译；不传时保持“最新 revision + 模型匹配”。
- 现有 `GET /planning/options`、提交与报告接口字段不变。

## 部署影响

### 版本固定从“执行门槛”改为“验收建议”

平台不再因为工具、Adaptor、评分文件版本不同而阻塞执行。以下做法仍建议保留，用于正式验收和证据记录：

- 在执行镜像内核对 `git -C /benchmark rev-parse HEAD`、评分文件 SHA-256。
- 记录实际 AISBench/Harbor/Adaptor 版本与预期版本。
- 对需要严格口径的正式报告，仍使用与 Profile 一致的固定镜像和工具提交。

### 执行模板生成脚本

`render_evaluation_resources.py` 的 `--revision` 仍作为目标 Profile 的预期提交。默认行为：

- 读取镜像实际 Revision。
- 与 `--revision` 不同时打印警告，并使用**实际 Revision** 生成模板。
- 传入 `--strict-revision` 时保留原先的严格失败行为，供正式验收使用。

### 故障排查文案

部署文档中原来的 `adaptor_revision_mismatch`、`harbor_revision_mismatch` 排查项，现在对应：

- Adaptor 实际不可导入 → `adaptor_unavailable`，仍需修复镜像。
- Harbor/AISBench 版本不同但可导入 → `warnings`，记录后继续；正式验收再决定是否固定版本。

## 兼容性

- 无新增 Alembic 迁移；不修改表、列、索引、触发器。
- `planned-run.v1` 冻结快照、`StandardInputCompilation.payload` 字段集合不变。
- 旧编译配置、历史任务、报告、续跑/重试记录继续可读。
- 控制台区块顺序、表格列、按钮位置、CSS 类名和样式文件未变。

## 验证

- 后端 `uv run ruff check .`：通过。
- 后端定向 pytest：164 passed、25 skipped（跳过为 PostgreSQL/Docker/SSH/Linux 等环境开关）。
- 前端 `npm run check:boundaries`、`npm run build`：通过。
- `backend/openapi.json` 仅新增接口/可选字段，无删除或必填变化。
- 新增的数据库集成测试（`standard-configs`、`input_ids`）已编写；本机无可用 PostgreSQL，按既有 skip 机制跳过。
