import { UpdatedTime } from "../../shared/ui/UpdatedTime";
import { TableWrap } from "../../shared/ui/TableWrap";
import { formatAccuracy, formatDuration } from "../../shared/format";
import { ExecutorFiles } from "./ExecutorFiles";
import { MonitorSnapshots, RunProgress } from "./RunMonitor";
import { SearchableSelect } from "../../shared/ui/SearchableSelect";
import { CopyIdentifier } from "../../shared/ui/CopyIdentifier";
import { SubmissionReview } from "./SubmissionReview";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import { ListPagination } from "../../shared/ui/ListPagination";
import { useEffect, useRef, useState } from "react";
import { CheckCircle2, CircleAlert, CircleDot, CircleMinus, CircleX, FileText, Layers, Play } from "lucide-react";
import { apiGet, apiGetPage, apiPost } from "../../shared/api";
import type { Config, Resource, Run, RunDetail, Target } from "./types";
import { datasetSampleProgress, eligibleConfig, eligibleTarget, formatTime, isTerminal, resourceLabel, runLink, withSelected } from "./logic";
import { useDefaultConfig, useOptions } from "./hooks";
import { useExplorationSubmission } from "./submitIntent";
import { usePolling } from "../../shared/hooks/usePolling";
import { cleanupStatus, datasetStatus, executionStatus, taskStatus, validityLabels } from "../../shared/status";
import type { Report } from "../reporting/ReportView";
import { CaseHistory } from "../reporting/CaseHistory";
import { FollowUpConfirmation, type CaseTarget } from "./FollowUpConfirmation";
import { ExecutionRounds } from "./ExecutionRounds";

const terminal = (state: string) => isTerminal(state);
const time = formatTime;

const taskStatusIcons = {
  success: CheckCircle2, error: CircleX, warning: CircleAlert, info: CircleDot, neutral: CircleMinus,
};

function TaskListStatus({ state, outcome }: Pick<Run, "state" | "outcome">) {
  const { label, tone } = taskStatus(state);
  const Icon = taskStatusIcons[tone];
  const errors = state === "completed" ? outcome?.case_error_count ?? 0 : 0;
  return (
    <div className="run-state-stack">
      <span className={`run-status ${tone}`}><Icon size={14} aria-hidden="true" />{label}</span>
      {errors > 0 && <span className="run-case-note">
        {errors === outcome?.expected_cases ? "全部 " : ""}{errors} 个 Case 异常
      </span>}
    </div>
  );
}

export function EvaluationRuns({ runId = "", initialTarget = "", allowSubmit = false, debugEnabled = false }: { debugEnabled?: boolean; runId?: string; initialTarget?: string; allowSubmit?: boolean }) {
  const [caseFilter, setCaseFilter] = useState<{ dataset: string; state: string }>();
  const caseSection = useRef<HTMLElement>(null);
  function showCases(dataset: string, state = "") {
    setCaseFilter({ dataset, state });
    caseSection.current?.focus({ preventScroll: true });
    caseSection.current?.scrollIntoView({ block: "start" });
  }
  const [followUp, setFollowUp] = useState<{ runId: string; jobId?: string; target?: CaseTarget; cases?: CaseTarget[] }>();
  const configs = useOptions<Config>("/test-configs", allowSubmit);
  const targets = useOptions<Target>("/target-bindings", allowSubmit);
  const docker = useOptions<Resource>("/resources", allowSubmit);
  const ssh = useOptions<Resource>("/ssh-resources", allowSubmit);
  const monitored = useOptions<Resource>("/aisbench-monitored/resources", allowSubmit);
  const [resourceKind, setResourceKind] = useState("docker_local");
  const resources = resourceKind === "aisbench_monitor" ? monitored : resourceKind === "customer_ssh" ? ssh : docker;
  const [target, setTarget] = useState<Target | null>(null);
  const [resource, setResource] = useState<Resource | null>(null);
  const { config, setConfig, loadingDefault, defaultError, setDefaultError, reloadDefault } = useDefaultConfig(target);
  const { busy, setBusy, message, setMessage, submit } = useExplorationSubmission();
  const [statistics, setStatistics] = useState({ total: 0, active: 0, completed: 0, failed_cancelled: 0 });
  const [runs, setRuns] = useState<Run[]>([]);
  const [offset, setOffset] = useState(0);
  const [pageSize, setPageSize] = useState(15);
  const [next, setNext] = useState<number | null>(null);
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState("");
  const [selectedJob, selectJob] = useState("");
  const logSection = useRef<HTMLDivElement>(null);
  function showShardLog(id: string) {
    selectJob(id);
    logSection.current?.focus({ preventScroll: true });
    logSection.current?.scrollIntoView({ block: "nearest" });
  }
  const [detailTab, setDetailTab] = useState("运行概览");
  const [detail, setDetail] = useState<RunDetail | null>(null);
  const [reportEvidence, setReportEvidence] = useState<unknown>(null);
  const [detailError, setDetailError] = useState("");
  const [includeTest, setIncludeTest] = useState(false);
  const [statusFilter, setStatusFilter] = useState("全部状态");
  const [resourceFilter, setResourceFilter] = useState("全部资源");
  const [ownerFilter, setOwnerFilter] = useState("all");
  const [query, setQuery] = useState("");

  useEffect(() => {
    if (!initialTarget) return;
    const controller = new AbortController();
    setTarget(null); setConfig(null); setMessage("正在加载已保存服务…");
    apiGet<Target[]>(`/target-bindings?target_id=${encodeURIComponent(initialTarget)}`, controller.signal)
      .then((rows) => {
        if (controller.signal.aborted) return;
        if (!rows[0] || !eligibleTarget(rows[0])) { setMessage("服务不存在或不适用于当前GPQA探索路径。"); return; }
        setTarget(rows[0]); setMessage("已加载保存的服务，请确认配置和资源后提交。");
      }).catch(() => { if (!controller.signal.aborted) setMessage("服务读取失败，请返回服务配置重试。"); });
      return () => controller.abort();
  }, [initialTarget]);

  // A filter change invalidates in-flight list responses so slow answers never
  // replace results for the newly selected filters.
  const listGeneration = useRef(0);
  useEffect(() => {
    listGeneration.current += 1;
    setRuns([]);
    setNext(null);
    setListLoading(true);
  }, [offset, pageSize, statusFilter, resourceFilter, ownerFilter, query, includeTest]);
  usePolling(
    async () => {
      const generation = listGeneration.current;
      try {
        const page = await apiGetPage<Run[]>(`/evaluation-tasks?offset=${offset}&limit=${pageSize}&include_test=${debugEnabled && includeTest}&mine=${ownerFilter === "mine"}&state=${encodeURIComponent(statusFilter === "全部状态" ? "" : statusFilter === "执行中" ? "active" : statusFilter)}&resource_kind=${encodeURIComponent(resourceFilter === "全部资源" ? "" : resourceFilter)}&query=${encodeURIComponent(query)}`);
        if (generation !== listGeneration.current) return;
        setRuns(page.data);
        setNext(page.next_offset);
        if (page.statistics) setStatistics(page.statistics);
        setListError("");
        setListLoading(false);
      } catch {
        if (generation !== listGeneration.current) return;
        setListError("任务列表查询失败，恢复连接后自动重试；不能据此判断没有任务。");
        setListLoading(false);
      }
    },
    { intervalMs: 5000 },
  );
  useEffect(() => { setOffset(0); }, [statusFilter, resourceFilter, ownerFilter, query, includeTest]);

  // Terminal runs can still be reclaiming their dataset containers.
  usePolling(
    async () => {
      try {
        const row = await apiGet<RunDetail>(`/evaluation-tasks/${encodeURIComponent(runId)}`);
        setDetail(row);
        setDetailError("");
      } catch {
        setDetailError("任务不存在或查询失败；已显示的状态可能过期，请勿据此重新提交。");
      }
    },
    { enabled: Boolean(runId) && (!terminal(detail?.state || "") || Boolean(detail?.job_environments?.some(job => job.environment.state === "cleanup_pending") || detail?.datasets?.some(d => d.execution_environment?.state === "cleanup_pending"))), intervalMs: 2000 },
  );
  useEffect(() => { setDetail(null); selectJob(""); setDetailError(""); setDetailTab("运行概览"); setCaseFilter(undefined); setReportEvidence(null); }, [runId]);

  const action = async (kind: "cancel" | "cleanup") => {
    setBusy(true);
    try { await apiPost(`/evaluation-tasks/${runId}/${kind}`); setMessage(kind === "cleanup" ? "清理意图已保存；后台核验归档后重试，不会重新测评。" : "取消意图已保存；等待当前请求返回后停止后续样本，已产生的用量不会撤销。"); }
    catch { setMessage("操作未确认，请查询任务状态后重试。"); }
    finally { setBusy(false); }
  };
  const configRows = withSelected(configs.rows.filter(eligibleConfig), config);
  const targetRows = withSelected(targets.rows.filter(eligibleTarget), target);
  const resourceRows = withSelected(resources.rows.filter((row) => resourceKind !== "customer_ssh" || row.native_tool_root), resource);
  const filteredRuns = runs;
  const activeTab = detailTab;
  const detailStatus = detail && executionStatus(taskStatus(detail.state), detail.outcome);
  const caseErrors = detail?.outcome?.case_error_count ?? 0;
  const retryTarget = detail?.single_error_case;
  const detailTabs = ["运行概览", "执行日志", "测评产物", "监控快照", "配置快照"];
  const jobOutput = detail && <ExecutorFiles key={detail.id} runId={detail.id} currentRound={detail.current_round}
    active={!terminal(detail.state)} logs={activeTab === "执行日志"} debug={debugEnabled}
    onRetry={detail.job_retry_enabled && terminal(detail.state) ? jobId => setFollowUp({ runId: detail.id, jobId }) : undefined}
    selection={selectedJob} select={selectJob} datasets={[...new Set(detail.datasets?.map(d => d.dataset))]}
    legacy={!detail.snapshot?.dataset_configurations?.length} />;

  const frozen = detail?.snapshot?.dataset_configurations?.find(row =>
    row.config?.subcommand === "agentx" || row.config?.subcommand === "llm_perf");
  const performanceTask = Boolean(frozen);
  const agentx = frozen?.config?.subcommand === "agentx";
  const load = frozen?.config?.params;
  const loadFields = agentx
    ? [["Weka 语料", "variant"], ["模式", "run_mode"], ["会话并发", "concurrency"], ["每档时长（秒）", "duration"], ["Trace 上限", "trace_limit"]]
    : [["配置请求数", "requests"], ["并发数", "concurrency"], ["目标输入（token）", "input_tokens"], ["最大输出（token）", "max_output_tokens"]];
  const workload = loadFields.filter(([, key]) => load?.[key] != null).map(([label, key]) =>
    <div className="case-stat" key={key}><span>{label}</span><strong>{String(load?.[key])}</strong></div>);
  const summary = detail?.report?.summary.performance as { total_requests?: number; successful_requests?: number } | undefined;
  const reportId = !performanceTask && detail?.id === runId ? detail.report?.id : undefined;
  const [scoreReport, setScoreReport] = useState<Report | null>(null);
  useEffect(() => {
    setScoreReport(null);
    if (!reportId) return;
    const controller = new AbortController();
    apiGet<Report>(`/reports/${encodeURIComponent(reportId)}`, controller.signal)
      .then(report => {
        if (!controller.signal.aborted && report.evidence_status === "verified") setScoreReport(report);
      })
      .catch(() => {}); // Evidence unavailable: leave the score empty.
    return () => controller.abort();
  }, [reportId, runId]);
  const verified = scoreReport?.id === reportId && scoreReport?.run_id === runId ? scoreReport : null;
  const datasetResults = verified?.dataset_results;
  const singleDatasetAccuracy = datasetResults?.length === 1 && datasetResults[0].evidence_status === "verified" ? datasetResults[0].summary.accuracy : null;
  const reportAccuracy = typeof verified?.summary.accuracy === "number"
    ? verified.summary.accuracy
    : typeof singleDatasetAccuracy === "number" ? singleDatasetAccuracy : null;

  return (
    <div className="stack evaluation-runs">
      {allowSubmit && (
        <section className="card stack">
          <div><h2>新建探索测评</h2><p className="muted">GPQA Lite 使用固定原生 AISBench 路径，每次最多 5 个样本；远程 AISBench 最多 2048 输出 tokens，其他兼容路径最多 64，无自动重测。</p></div>
          <p><a href="#console">登记模型、服务与资源</a> · <a href="#config">维护配置、清单与 Profile</a></p>
          <label>探索模型服务 <SearchableSelect aria-label="探索模型服务" value={target?.id || ""} disabled={busy || targets.loading} onChange={(event) => setTarget(targetRows.find((row) => row.id === event.target.value) || null)}><option value="">请选择官方DeepSeek目标</option>{targetRows.map((row) => <option key={row.id} value={row.id}>{row.model_key} / {row.model_version} · {row.remote_model} · {row.id.slice(0, 8)}</option>)}</SearchableSelect></label>
          <label>探索配置 <SearchableSelect aria-label="探索配置" value={config?.id || ""} disabled={busy || loadingDefault} onChange={(event) => { setConfig(configRows.find((row) => row.id === event.target.value) || null); setDefaultError(""); }}><option value="">请选择已绑定Profile的Lite配置</option>{configRows.map((row) => <option key={row.id} value={row.id}>{row.display_name} · {row.version_label}</option>)}</SearchableSelect></label>
          {loadingDefault && <p role="status">正在读取模型默认配置…</p>}{defaultError && <p role="status">{defaultError}</p>}
          <button disabled={busy || !target || loadingDefault} onClick={reloadDefault}>重新加载模型默认配置</button>
          <label>探索资源接入方式<select aria-label="探索资源接入方式" value={resourceKind} disabled={busy} onChange={(event) => { setResourceKind(event.target.value); setResource(null); }}><option value="docker_local">本机Docker</option><option value="customer_ssh">客户SSH服务器</option><option value="aisbench_monitor">远程 AISBench（运行监控）</option></select></label>
          <label>探索执行资源 <SearchableSelect aria-label="探索执行资源" value={resource?.id || ""} disabled={busy || resources.loading} onChange={(event) => setResource(resourceRows.find((row) => row.id === event.target.value) || null)}><option value="">请选择资源</option>{resourceRows.map((row) => <option key={row.id} value={row.id}>{row.binding_key}</option>)}</SearchableSelect></label>
          {[configs, targets, resources].some((source) => source.error) && <p role="alert">选项加载失败。<button onClick={() => { configs.retry(); targets.retry(); resources.retry(); }}>重试选项加载</button></p>}
          <p className="muted">配置须为 GPQA 单数据集、Lite、并发 1、temperature=0、top_p=1。每页 20 条，翻页保留已选项，提交时后台再次校验。</p>
          <SubmissionReview config={loadingDefault ? null : config} target={target} resource={resource} resourceKind={resourceKind} busy={busy} submit={() => void submit(config, target, resource, resourceKind)} />
        </section>
      )}
      {message && <p role="status">{message}</p>}{listError && <p role="alert">{listError}</p>}

      {!runId && !initialTarget && (
        <>
          <div className="stats task-stats" aria-label="筛选结果任务统计">
            <section className="card"><div className="stat-icon"><Layers /></div><div>筛选结果任务<strong>{statistics.total}</strong></div></section>
            <section className="card"><div className="stat-icon tone-1"><Play /></div><div>执行中<strong>{statistics.active}</strong></div></section>
            <section className="card"><div className="stat-icon tone-2"><CheckCircle2 /></div><div>已完成<strong>{statistics.completed}</strong></div></section>
            <section className="card"><div className="stat-icon tone-3"><CircleAlert /></div><div>失败 / 取消<strong>{statistics.failed_cancelled}</strong></div></section>
          </div>
          <section className="card stack">
            <div className="spread"><div><h2>测评任务</h2><p className="muted">统计与筛选覆盖全部匹配任务；列表按页展示。</p></div><a className="link" href="#console">发起测评</a></div>
            <div className="filters">
              <label className="select-field"><span>状态</span><select aria-label="任务状态筛选" value={statusFilter} onChange={(event) => setStatusFilter(event.target.value)}><option>全部状态</option><option>执行中</option><option value="completed">已完成</option><option value="completed_with_errors">已完成（含异常 Case）</option><option value="failed">执行失败</option><option value="cancelled">已取消</option></select></label>
              <label className="select-field"><span>资源</span><select aria-label="任务资源筛选" value={resourceFilter} onChange={(event) => setResourceFilter(event.target.value)}><option value="全部资源">全部资源</option><option value="docker_local">本机 Docker</option><option value="customer_ssh">客户 SSH 服务器</option><option value="aisbench_monitor">远程 AISBench</option></select></label>
              {debugEnabled && <label><input type="checkbox" checked={includeTest} onChange={event => setIncludeTest(event.target.checked)} /> 包含验证任务</label>}
              <label className="search"><input aria-label="搜索任务" placeholder="搜索任务 ID 或模型" value={query} onChange={(event) => setQuery(event.target.value)} /></label>
              <label className="select-field"><span>创建人</span><select aria-label="任务创建人筛选" value={ownerFilter} onChange={(event) => setOwnerFilter(event.target.value)}><option value="all">所有人</option><option value="mine">只看我</option></select></label>
            </div>

            <TableWrap>
              <table className="evaluation-run-table">
                <thead><tr>
                  <th>任务</th><th>模型</th><th>数据集</th>
                  <th className="run-sample-count" title="提交时选定的计划样本总数">样本数</th>
                  <th>资源</th><th className="run-state-column">状态</th><th className="run-report-column">报告</th>
                  <th>创建人</th><th>创建时间</th><th>更新时间</th><th>操作</th>
                </tr></thead>
                <tbody>{filteredRuns.map(row => <tr key={row.id}>
                  <td><a className="link strong" href={runLink(row.id)} title={row.id}>任务 {row.id.slice(0, 8)}</a></td>
                  <td>{row.remote_model || "—"}</td>
                  <td>{row.datasets?.join("、") || "历史测评"}</td>
                  <td className="run-sample-count">{row.sample_count ?? "—"}</td>
                  <td>{resourceLabel(row.resource_kind)}</td>
                  <td className="run-state-column"><TaskListStatus state={row.state} outcome={row.outcome} /></td>
                  <td className="run-report-column">{row.report_id
                    ? <a className="run-report-action" aria-label={`查看任务 ${row.id.slice(0, 8)} 的报告`} href={`#report/${row.report_id}`}>查看报告</a>
                    : <span className="run-report-empty">未生成</span>}</td>
                  <td>{row.created_by_name || "—"}</td>
                  <td>{time(row.created_at)}</td>
                  <td><UpdatedTime updatedAt={row.updated_at} createdAt={row.created_at} /></td>
                  <td><a className="link" href={runLink(row.id)}>查看</a>{" "}
                    {row.follow_up_enabled && row.state === "cancelled" && <button className="link" type="button" onClick={() => setFollowUp({ runId: row.id })}>续跑测评</button>}</td>
                </tr>)}</tbody>
              </table>
              {!filteredRuns.length && <div className="empty">{listLoading ? "任务加载中…" : listError ? "任务查询失败" : "当前页没有符合条件的任务"}</div>}
            </TableWrap>
            <ListPagination total={listLoading || listError ? undefined : statistics.total} label="任务" offset={offset} nextOffset={next} pageSize={pageSize} onOffsetChange={setOffset} onPageSizeChange={setPageSize} disabled={busy} />
          </section>
        </>
      )}

      {runId && !detail && !detailError && <p role="status">正在读取任务详情…</p>}
      {detailError && <p role="alert">{detailError}</p>}
      {detail && (
        <article key={detail.id} className="card stack execution-detail restored-detail" data-testid="evaluation-detail">
          <header className="run-heading">
            <div className="run-heading-row">
              <div className="detail-title">
                <h1 title={detail.id}>任务 {detail.id.slice(0, 8)}</h1>
                <span className={`run-status ${detailStatus?.tone}`} data-testid="evaluation-state">
                  {(detail.state === "failed" || caseErrors > 0) && <CircleAlert size={15} aria-hidden="true" />}{detailStatus?.label}
                </span>
              </div>
              {(!terminal(detail.state) || detail.report) && (
                <div className="inline">
                  {!terminal(detail.state) && <button disabled={busy} onClick={() => void action("cancel")}>取消测评</button>}
                  {detail.report && <a className="primary button" href={`#report/${detail.report.id}`}>
                    <FileText size={16} aria-hidden="true" />查看报告
                  </a>}
                </div>
              )}
            </div>
            <dl className="execution-meta">
              <div><dt>模型</dt> <dd>{detail.snapshot?.remote_model || "—"}</dd></div>
              <div><dt>运行方式</dt> <dd>{performanceTask ? (agentx ? "AgentX 轨迹回放" : "普通推理") : <>{detail.snapshot?.dataset_concurrency != null
                ? (detail.snapshot.dataset_concurrency > 1 ? "并行" : "串行")
                : (detail.datasets?.length === 1 ? "串行" : "待确认")} · 探索</>}</dd></div>
              <div><dt>资源</dt> <dd>{resourceLabel(detail.snapshot?.resource_kind)}</dd></div>
              <div><dt>创建时间</dt> <dd>{time(detail.created_at)}</dd></div>
            </dl>
          </header>
          <div className="tabs run-detail-tabs" role="group" aria-label="任务详情视图">
            {detailTabs.map(name => <button key={name} aria-pressed={activeTab === name}
              className={activeTab === name ? "active" : ""} onClick={() => setDetailTab(name)}>{name}</button>)}
          </div>
          {detail.execution_unresolved && <p className="notice" role="alert">执行状态待查证，资源占用和已有记录已保留，请勿重复提交。</p>}
          {activeTab === "配置快照" ? <section data-testid="run-snapshot"><h3>本次配置快照</h3>{performanceTask ? <div className="task-overview-stats">{workload}</div> : <><dl className="detail-properties"><div><dt>执行参数</dt><dd>{detail.snapshot?.parameters ? Object.entries(detail.snapshot.parameters).map(([key, value]) => `${({output:"回答长度", concurrency:"并发数", temperature:"随机性", top_p:"候选范围", scope:"范围"} as Record<string,string>)[key] || key}：${String(value)}`).join("；") : "暂无信息"}</dd></div><div><dt>样本清单</dt><dd>{detail.snapshot?.manifest_id || "暂无信息"}</dd></div><div><dt>工具版本</dt><dd>{String(detail.snapshot?.tool?.revision || "暂无信息")}</dd></div><div><dt>在线 badcase 检测</dt><dd>{detail.snapshot?.online_badcase ? "开启（仅打标，不中断生成）" : "未启用"}</dd></div></dl><p className="muted">本次提交时冻结，后续配置修改不会影响历史任务。</p><dl className="detail-properties"><div><dt>模型</dt><dd>{detail.snapshot?.remote_model || "—"}</dd></div><div><dt>样本数</dt><dd>{detail.snapshot?.sample_count ?? "—"}</dd></div><div><dt>配置版本</dt><dd>{detail.snapshot?.config_version_id || "—"}</dd></div></dl></>}<ManagementDrawer title="查看完整快照与校验值"><pre className="snapshot">{JSON.stringify(detail.snapshot, null, 2)}</pre></ManagementDrawer></section> : activeTab === "测评产物" ? (
            jobOutput
          ) : activeTab === "执行日志" ? (
            <>
            {(detail.follow_up_enabled || detail.job_retry_enabled) && <ExecutionRounds key={`rounds-${detail.id}`} runId={detail.id} state={detail.state} selectJob={showShardLog} />}
            <div ref={logSection} tabIndex={-1}>{jobOutput}</div>
            <div className="detail-bottom-meta"><span data-testid="cleanup-state">资源清理：{cleanupStatus(detail.cleanup.state).label}</span>{["failed", "not_scheduled"].includes(detail.cleanup.state) && detail.report && <button disabled={busy} onClick={() => void action("cleanup")}>重试资源清理</button>}<ManagementDrawer title="任务标识与归档记录"><h3>状态记录</h3><ol>{detail.events?.map((event) => <li key={event.seq}>{time(event.created_at)} · {({ results_recovered: "结果恢复完成（未重跑）", accepted: "已接收", queued: "排队", preparing: "准备环境", running: "开始执行", aggregating: "汇总结果", completed: "执行完成", failed: "执行失败", cancelled: "取消确认", cancelling: "取消中", execution_unresolved: "结果待查证", execution_cleaned: "清理确认", execution_cleanup_pending: "等待清理" } as Record<string, string>)[event.type] || "状态变更"}</li>)}</ol><p>运行 ID：{detail.id}</p><CopyIdentifier value={detail.id} /><p>清理尝试：{detail.cleanup.attempt_count} 次</p><p data-testid="evaluation-validity">历史报告状态：{detail.report?.validity || "未归档"}</p><p>历史摘要不代表当前证据完整，成绩以报告核验结果为准。</p><pre className="snapshot" data-testid="evaluation-summary">{JSON.stringify(detail.report?.summary || {}, null, 2)}</pre></ManagementDrawer></div>
            </>
          ) : activeTab === "监控快照" ? (
            <MonitorSnapshots key={detail.id} runId={detail.id} terminal={terminal(detail.state)} results={detail.datasets} jobs={detail.job_environments} />
          ) : <>
            <section className="run-section run-summary" aria-label="执行摘要">
              <RunProgress
                caseErrors={caseErrors}
                action={retryTarget && detail.follow_up_enabled
                  ? <button className="link" onClick={() => setFollowUp({ runId: detail.id, target: retryTarget })}>重试 1 个异常 Case</button>
                  : caseErrors > 0 ? <button className="link" onClick={() => showCases("", "current_errors")}>查看 {caseErrors} 个异常 Case</button>
                  : !performanceTask && (detail.state === "failed" || Number(detail.report?.summary.failed_samples) > 0)
                  && <button className="link" onClick={() => showCases("", "failed")}>查看失败样本</button>}
                performanceTask={performanceTask} results={detail.datasets} runId={detail.id}
                terminal={terminal(detail.state)} state={detail.state} stage={taskStatus(detail.state).label}
                createdAt={detail.created_at} events={detail.events}
              />
              {!performanceTask && <dl className="task-overview-stats run-metric-cards" aria-label="样本与报告指标">
                {([
                  ["计划样本", detail.snapshot?.sample_count],
                  ["执行成功", detail.outcome?.state === "completed"
                    ? detail.outcome.expected_cases - caseErrors : detail.report?.summary.successful_samples],
                  ["执行异常", detail.outcome?.case_error_count ?? detail.report?.summary.failed_samples],
                  ["缺测样本", detail.report?.summary.missing_samples],
                  ["判分准确率", formatAccuracy(reportAccuracy)],
                  ["报告有效性", detail.report ? validityLabels[detail.report.validity] ?? "状态待确认" : "未生成"],
                ] as const).map(([label, value]) => <div className="case-stat" key={label}>
                  <dt>{label}</dt>
                  <dd className={label === "执行异常" && Number(value) > 0 ? "failed-count" : undefined}>{String(value ?? "—")}</dd>
                </div>)}
              </dl>}
              {caseErrors > 0 && caseErrors === detail.outcome?.expected_cases &&
                <p role="status">全部 {caseErrors} 个 Case 执行异常。{typeof reportAccuracy === "number" ? `报告准确率为 ${formatAccuracy(reportAccuracy)}。` : "当前无可展示的准确率。"}</p>}
              {detail.state === "cancelling" && <p className="notice" role="status">正在确认远端停止，资源仍保留占用。{detail.cancel_requested_at && ` 请求于 ${time(detail.cancel_requested_at)}`}</p>}
              {(["failed", "pending", "running", "not_scheduled"].includes(detail.cleanup.state) ||
                detail.datasets?.some(row => row.execution_environment?.state === "cleanup_pending")) &&
                <p className="notice" role="status">资源清理待确认。
                  <button className="link" onClick={() => setDetailTab("执行日志")}>查看清理状态</button></p>}
            </section>
            {performanceTask ? <section className="run-section"><h2>性能负载与执行记录</h2>
              <div className="task-overview-stats">{workload}
                {typeof summary?.total_requests === "number" && <div className="case-stat"><span>归档请求数</span><strong>{summary.total_requests}</strong></div>}
                {typeof summary?.successful_requests === "number" && <div className="case-stat"><span>成功请求数</span><strong>{summary.successful_requests}</strong></div>}
              </div>
              {detail.datasets?.map(d => <p key={d.id}><b>{d.dataset}</b> · {datasetStatus(d.state).label} · {formatDuration(d.actual_duration_sec)}</p>)}
              {detail.report && <a className="link" href={`#report/${detail.report.id}`}>查看性能指标和原生 CSV</a>}
            </section> : <>
            {!!detail.datasets?.length && <section className="run-section" aria-label="数据集执行结果">
              <div className="spread"><h2>数据集执行结果</h2>
                {detail.dataset_report && <ManagementDrawer title="数据集报告与证据">
                  <button onClick={() => void apiGet(`/evaluation-tasks/${detail.id}/report`).then(setReportEvidence).catch(() => setMessage("报告证据读取或完整性校验失败"))}>读取归档报告</button>
                  {reportEvidence != null && <pre className="snapshot">{JSON.stringify(reportEvidence, null, 2)}</pre>}
                </ManagementDrawer>}
              </div>
              <TableWrap><table><thead><tr><th>数据集</th><th>执行状态</th><th>已归档样本</th><th>准确率</th><th>耗时</th><th>操作</th></tr></thead>
                <tbody>{detail.datasets.map(d => {
                  const result = datasetResults?.find(row => row.dataset_key === d.dataset);
                  const accuracy = result?.evidence_status === "verified" ? result.summary.accuracy
                    : !datasetResults?.length && detail.datasets?.length === 1 ? verified?.summary.accuracy : null;
                  const reason = d.summary?.diagnostic || d.summary?.reason;
                  const status = executionStatus(datasetStatus(d.state), d.outcome);
                  return <tr key={d.id}>
                    <td><b>{d.dataset}</b></td>
                    <td><span className={`run-status ${status.tone}`}>{status.label}</span>
                      {Boolean(reason) && <span className="dataset-diagnostic">{String(reason)}</span>}
                      {datasetSampleProgress(d)?.stale && <span className="dataset-diagnostic">样本观测已过期</span>}
                    </td>
                    <td>{String(d.summary?.observed_cases ?? "—")} / {String(d.summary?.expected_cases ?? d.selected_cases ?? "—")}</td>
                    <td>{formatAccuracy(accuracy)}</td>
                    <td>{formatDuration(d.actual_duration_sec)}</td>
                    <td><button className="link" onClick={() => showCases(d.dataset)}>查看样本</button></td>
                  </tr>;
                })}</tbody>
              </table></TableWrap>
            </section>}
            {detail.datasets?.some(d => d.summary?.recovery_report_id) && <p className="notice">本任务已从同次执行的原始产物恢复评分与归档；原失败历史保留，未重新调用模型。正式成绩见关联报告。</p>}
            <section id="case-detail" ref={caseSection} tabIndex={-1} className="run-section" data-testid="case-detail" aria-label="样本执行记录">
              {!terminal(detail.state) && detail.datasets?.map(dataset => {
                const progress = dataset.summary?.progress as { finished_sample_ids?: string[] } | undefined;
                const ids = progress?.finished_sample_ids;
                if (!Array.isArray(ids) || !ids.length) return null;
                return <section key={dataset.id}>
                  <h3>{dataset.dataset} 已结束的样本（{ids.length}）</h3>
                  <p className="muted">执行器已写出这些样本的结果。归档后可在下方查看每次尝试和评分。</p>
                  <ul>{ids.map(id => <li key={id}>{id}</li>)}</ul>
                </section>;
              })}
              <CaseHistory key={`${detail.id}:${terminal(detail.state)}`} initialRun={detail.id} taskView hasOutcome={Boolean(detail.outcome)} filterRequest={caseFilter} showPending={detail.follow_up_enabled && (detail.state === "failed" || detail.state === "cancelled")} datasets={detail.datasets?.map(d => d.dataset) ?? []}
                onBatchRetry={detail.follow_up_enabled && terminal(detail.state) ? cases => setFollowUp({ runId: detail.id, cases }) : undefined}
                onRetry={detail.follow_up_enabled && terminal(detail.state) ? (dataset_key, sample_id) => setFollowUp({
                  runId: detail.id, target: { dataset_key, sample_id },
                }) : undefined} />
            </section>
            </>}

          </>}
        </article>
      )}
      {followUp && <FollowUpConfirmation
        key={JSON.stringify([followUp.runId, followUp.jobId, followUp.target, followUp.cases])} {...followUp}
        onClose={() => setFollowUp(undefined)} onAccepted={() => {
          const acceptedRun = followUp.runId;
          setFollowUp(undefined);
          setMessage("执行请求已受理，任务详情将显示本轮状态。");
          if (runId === acceptedRun) {
            if (followUp.jobId) selectJob("");
            void apiGet<RunDetail>(`/evaluation-tasks/${encodeURIComponent(acceptedRun)}`)
              .then(setDetail).catch(() => { setDetail(null); });
          }
        }} />}
    </div>
  );
}
