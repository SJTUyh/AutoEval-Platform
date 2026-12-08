# 任务报告与恢复归档

## 业务约束

一次任务保留追加式报告版本，只有一份当前报告；`evaluation_report.version` 是报告版本，`execution_round` 是成绩所属的真实执行轮次。task-report.v2 内的 datasets 分别保存各数据集冻结参数、成绩、标准基线来源和证据引用；顶层 accuracy 为 null。原 gpqa-report.v1、planned-report.v1 继续可读。

原始状态事件、Case 尝试、UnifiedCollection 不改写。明确执行恢复完成操作时，追加 results_recovered 事件保存旧状态和旧数据集摘要，再更新当前状态与监控投影。result_archive_revision 追加保存恢复结果，记录父归档 UUID / SHA-256、原快照哈希、恢复原因、操作者、方法版本以及每份评分源文件的 SHA-256。修订表示对同一次执行的证据恢复，不新增测评尝试。

恢复要求终态任务、样本身份 / trial 名称 / 结束时间一致，两份原生 accuracy 一致且无执行异常。拒绝缺失、额外 trial、来源哈希不一致、修改原执行事实。Harbor 未知 token 保持 null。

报告发布显式选择修订 UUID，不自动取“最近一条”。同内容重复恢复 / 发布幂等。已有不同内容的正式报告时拒绝覆盖，不能用此命令替换已发布成绩；本次 a1452c45 尚无正式报告，可以首次生成恢复报告。原有 planned-report 失败摘要继续保留。

## 本地部署与恢复入口

先备份目标数据库和对象，再应用新增迁移：

```powershell
cd backend
uv run alembic upgrade head
```

迁移仅新增 result_archive_revision。迁移环境先注册 FK 依赖，修复从旧版本升级时 ORM DDL 推导出 NullType 的问题，不改写旧迁移。

由受保护文件提供本次 trial -> {result.json: 原文, verifier/reward.json: 原文} 映射，不能填写人工成绩。运行环境使用已有数据库 / S3 配置：

```text
python -m autoeval.reporting.recover_results RUN_UUID /protected/native-score-files.json --reason "原始评分证据因内联额度丢失，从同次 Harbor 产物恢复"
```

命令不启动执行器、不调用模型、不更新任务终态；从原始 raw_result 对象核对输入，先追加 AutomationBench 修订，再为任务所有数据集生成一份报告。事务失败时回滚数据库；已上传的内容寻址对象不会引用为有效报告，后续重试可复用。

## AISBench 原生总分回补

迁移 `0050_report_execution_round` 将报告版本与执行轮次分开，避免为首轮追加报告版本后占用未来的续跑轮次。已有报告的 `execution_round` 按原 version 回填，旧 ID、对象和核验规则不变。

对于已有原始统一结果、但旧报告仅因部分 Case 失败而没有成绩的任务，可在 API 环境执行内部命令：

```text
python -m autoeval.reporting.recover_results RUN_UUID --republish-native-summary --expected-report-sha256 OLD_REPORT_SHA256 --reason "读取同次 AISBench 原生汇总，追加失败任务准确率报告"
```

该模式只接受 failed 终态、原始首轮、单数据集和 original 归档；存在后续执行轮次时拒绝回写。llm_accuracy 使用原生 `raw_accuracy`，Harbor 使用原生 `avg_score` 对应的 `total_score`，两者都必须与冻结清单、Case 分布和原生计数一致。只有 predictions 而没有可核验原生汇总时不出总分。

命令追加当前报告并记录旧报告 ID/SHA、原统一结果 SHA、原因和方法版本；相同输入重复执行幂等。它不从日志或 CSV 读取人工可改写的成绩，不启动执行器、适配器或模型，不新增 Case 尝试，也不改变失败状态、partial validity、异常 Case 空分、榜单或有效历史审批规则。

## 已取消的 DeepSWE 作业恢复

SSH 作业的统一结果先于可选文件预览入库。报告管理、任务详情和榜单按两位小数显示成绩，报告证据保留原始数值。

首轮单数据集任务因 `recorded_container_missing` 取消、旧报告没有结果归档时，可以使用原 SSH 节点的持久化输出恢复。在完成目标库与对象存储备份后，为一次性恢复进程提供平台 API 环境，并将原节点的 `/data/autoeval/outputs/<run_uuid>` **按相同绝对路径只读挂载**。目录应包含子作业目录和同级隐藏归属回执。取原始报告完整 SHA-256，然后从后端环境执行：

```text
python -m autoeval.reporting.recover_results RUN_UUID --recover-mounted-output --expected-report-sha256 OLD_REPORT_SHA256 --reason "从同一次 DeepSWE 作业的持久化输出恢复"
```

恢复核对数据库登记的路径、归属回执、冻结样本及结构化评分，按原轮次归档 Case 并追加报告。原任务保持已取消，旧报告可按 ID 查阅。缺少统一结果、存在后续轮次或不能核验成绩时，事务回滚。核对新报告的证据状态、已归档样本数及准确率后，可移除恢复进程的只读挂载。

## 查询和页面

- `/reports`、`/reports/{id}`：一任务一行，dataset_results 返回各数据集成绩及独立基线比较。
- `/evaluation-tasks/{id}/report`：优先读取正式任务报告；旧任务兼容原归档。
- `/runs/{id}/monitor/log?dataset_key=...`：按数据集查询日志，多数据集不传筛选返回 409，避免任取一份日志。
- `/runs/{id}/case-executions?dataset_key=...`：原始 Case 历史不变。
- `/runs/{id}/result-revisions` 和 `/runs/{id}/result-revisions/{revision}/cases`：显式查看恢复版本，支持分页、数据集、样本及状态筛选。
- 任务与报告页面均提供 Case 数据集筛选和原始 / 恢复证据切换；恢复证据展示父归档、文件哈希和来源，不伪造 Trace。
- 候选榜单按每个数据集的冻结条件独立分组；同一报告可包含多个数据集候选，无综合分。人工提名使用 `report-{报告UUID}:{dataset_key}` 区分同报告数据集，正式审批流程保持不变。

## 验证范围（2026-11-18）

本地 PostgreSQL 16.6：迁移通过；事务内恢复 / 发布、重复导入唯一性、拒绝覆盖正式报告、保留旧状态与归档通过，测试记录最终回滚。对象存储在此项数据库测试中使用受控替身。

本地浏览器：固定产物验证多数据集报告图表、Case 数据集筛选、恢复版本选择通过，无模型调用。服务器现有真实产物只读试算：600 条评分完整，1200 个评分文件哈希，349/600 = 58.1667%；未知 token 未填零。现已部署并写入正式恢复报告及两条已审批榜单；详见 [部署与恢复验收记录](task-report-recovery-deployment-2026-11-18.md)。

回补只增加报告版本，执行轮次仍为首轮。随后第一次单 Case 重试从首轮执行记录继承未选样本。任务详情保留每个数据集的实际执行状态；概览和数据集表中的准确率读取已校验报告，证据缺失或校验失败时显示「—」。

## SSH 任务执行结束后归档待重试

当执行器已有终态而数据集摘要含 `archive_pending` 时，保留该作业的 Runner 和输出挂载。核对冻结的作业 ID、容器 ID、终态回执和文件归属。隔离执行器的 `output/` 逻辑路径使用已登记的宿主机挂载，历史作业沿用原作业目录。

同一次执行活动内，归档失败后依次等待 4 秒、8 秒。连续确定性校验错误达到三次时暂停自动归档，临时错误会清零连续校验失败次数，重试间隔最多 300 秒。普通附件预览不可用时保留附件状态并继续归档评分；存储归属不匹配时拒绝归档。任务详情的数据集诊断显示重试或暂停原因。修复原因后，在确认该 Worker 上其他活动可安全交接的前提下切换 planning-execution Worker，让 Temporal 重试原执行活动。核对原 child 的样本、报告、对象哈希和环境回收后完成恢复。

归档暂停期间仍核对远端状态。若用户取消任务，确认远端已结束后再尝试一次归档。归档仍失败时，子任务记录为已取消，保留归档待处理诊断。隔离 Runner 按现有回收流程保存作业现场，保存失败时保留容器和租约等待回收重试。

## 报告列表与证据校验

报告管理和首页通过 `GET /api/autoeval/v1/reports?summary_only=true&evidence_check=deferred` 读取归档摘要。列表中的归档准确率对应报告生成时的成绩，证据状态为 `not_checked`（待校验）。详情和录入有效历史时会实时读取并核验证据。管理员可显式确认将已完成的真实精度测评的部分有效报告录入历史；接口需传 `decision=approve` 和 `accept_partial=true`。审核保留原始有效性，并在审计中记录确认。Badcase 历史对比使用已核验且有评分的样本。默认查询模式 `live` 返回当前校验结果，数据工作台继续使用该模式。
