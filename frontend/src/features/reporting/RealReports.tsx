import { reviewDecision } from "./reportReview";
import { UpdatedTime } from "../../shared/ui/UpdatedTime";
import { formatAccuracy } from "../../shared/format";
import { validityLabels } from "../../shared/status";
import { ListPagination } from "../../shared/ui/ListPagination";
import { useEffect, useRef, useState } from "react";
import { Ellipsis, RefreshCw, Search } from "lucide-react";
import { ReportView, type Report } from "./ReportView";
import { apiGetPage, apiPost } from "../../shared/api";

const reviewLabels: Record<string, string> = {
  pending: "未录入",
  approved: "已录入有效历史",
  revoked: "已撤销",
};

function analysisLabel(value: string) {
  return ({
    completed: "分析成功", succeeded: "分析成功", failed: "分析失败", pending: "待分析",
    queued: "排队中", running: "分析中", not_enabled: "未启用", not_queued: "待排队",
    unresolved: "待查证", not_requested: "未分析",
  }[value] || "暂无分析");
}

function reviewUnavailable(row: Report) {
  if (row.task_type === "performance") return "性能报告不参与有效历史评审。";
  if (row.review_status === "approved") return "";
  if (row.execution_origin === "simulation") return "模拟报告不参与有效历史评审。";
  if (!["verified", "not_checked"].includes(row.evidence_status)) return "原始证据不可用。";
  if (!["complete", "partial"].includes(row.validity)) return "报告缺少可审核的有效结果。";
  return "";
}

function CatalogRow({ row, busy, open, review }: {
  row: Report;
  busy: boolean;
  open: (id: string) => void;
  review: (row: Report) => void;
}) {
  const { summary } = row;
  const performance = row.task_type === "performance";
  const singleDataset = summary.dataset_results?.length === 1 ? summary.dataset_results[0] : undefined;
  const metricSummary = summary.accuracy == null && singleDataset ? singleDataset.summary : summary;
  const deferred = row.evidence_status === "not_checked";
  const accuracy = (deferred || row.evidence_status === "verified") && typeof metricSummary.accuracy === "number"
    ? metricSummary.accuracy
    : null;
  const nativeSummary = metricSummary.metric_conversion === "verified_native_summary";
  const scoredSubset = metricSummary.metric_scope === "successful_samples_only" ||
    (!metricSummary.metric_scope && row.validity === "partial" &&
      metricSummary.successful_samples > 0 && metricSummary.successful_samples < metricSummary.expected_samples);
  const dataset = singleDataset?.dataset_key || row.dataset_key || (performance ? "" : "GPQA");
  const scope = summary.subset_scope === "lite" ? "Lite" : summary.subset_scope;
  const datasetLabel = [dataset, scope].filter(Boolean).join(" · ");
  const validity = performance
    ? (row.validity === "complete" ? "性能结果完整" : "性能结果不完整")
    : validityLabels[row.validity] || "状态待确认";
  const reason = busy ? "正在更新审核状态。" : reviewUnavailable(row);
  const menuId = `report-actions-${row.id}`;
  const item = useRef<HTMLButtonElement>(null);

  return (
    <tr>
      <td><span title={row.id}>{row.id.slice(0, 8)}</span><small title={row.run_id}>任务：{row.run_id.slice(0, 8)}</small></td>
      <td className="report-model"><span title={row.remote_model}>{row.remote_model}</span><small title={datasetLabel}>{datasetLabel}</small></td>
      <td className="report-coverage">{performance ? "性能测评" : <>
        <span>成功 <span className="report-metric">{summary.successful_samples}/{summary.expected_samples}</span></span>
        <small>执行 {summary.executed_attempts} 次 · 失败 {summary.failed_samples} · 缺测 {summary.missing_samples}</small>
      </>}</td>
      <td className="report-accuracy">{accuracy == null ? "—" : <span className="report-metric">{formatAccuracy(accuracy)}</span>}
        {accuracy != null && nativeSummary && <small>AISBench 原生总分</small>}
        {accuracy != null && !performance && !nativeSummary && scoredSubset && <small>仅成功样本</small>}
      </td>
      <td>
        <span className={`report-validity-badge ${row.validity === "complete" ? "complete" : row.validity === "partial" ? "partial" : "error"}`}>{validity}</span>
        <small className="report-analysis-status">分析 · {analysisLabel(row.analysis_status)}</small>
        {deferred ? <small>证据待校验</small> : row.evidence_status !== "verified" && <small>原始证据暂不可用，成绩不参与比较。</small>}
      </td>
      <td>
        <span className={`badge ${row.review_status === "approved" ? "green" : row.review_status === "revoked" ? "orange" : "neutral"}`}>
          {reviewLabels[row.review_status] || row.review_status}
        </span>
        {row.reviewed_at && <small>{new Date(row.reviewed_at).toLocaleString("zh-CN")}</small>}
      </td>
      <td>{row.created_by_name || "—"}</td>
      <td><time dateTime={row.created_at}>{new Date(row.created_at).toLocaleString("zh-CN")}</time></td>
      <td><UpdatedTime updatedAt={row.updated_at} reviewedAt={row.reviewed_at} createdAt={row.created_at} /></td>
      <td>
        <div className="report-actions">
          <button className="run-report-action" onClick={() => open(row.id)}>查看报告</button>
          <button className="report-more" aria-label="更多" title="更多" aria-haspopup="menu" popoverTarget={menuId}><Ellipsis size={17} /></button>
          <div id={menuId} className="report-review-menu" popover="auto" role="menu" aria-label="有效历史操作"
            onToggle={event => { if (event.newState === "open") item.current?.focus(); }}
            onBlur={event => {
              const next = event.relatedTarget;
              if (next instanceof HTMLButtonElement && next.popoverTargetElement === event.currentTarget) return;
              if (!event.currentTarget.contains(next)) event.currentTarget.hidePopover();
            }}>
            <button ref={item} role="menuitem" aria-disabled={!!reason} aria-describedby={reason ? `${menuId}-reason` : undefined}
              onClick={event => {
                if (reason) return;
                event.currentTarget.closest<HTMLElement>("[popover]")?.hidePopover();
                review(row);
              }}>
              {row.review_status === "approved" ? "撤销有效历史" : "录入为有效历史"}
            </button>
            {reason && <small id={`${menuId}-reason`}>{reason}</small>}
          </div>
        </div>
      </td>
    </tr>
  );
}

export function RealReports({ reportId, open }: { reportId?: string; open: (id: string) => void }) {
  const [query, setQuery] = useState("");
  const [model, setModel] = useState("");
  const [owner, setOwner] = useState("all");
  const [taskType, setTaskType] = useState("");
  const [analysis, setAnalysis] = useState("");
  const [rows, setRows] = useState<Report[]>([]);
  const [offset, setOffset] = useState(0);
  const [pageSize, setPageSize] = useState(15);
  const [message, setMessage] = useState("");
  const [loading, setLoading] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [reviewing, setReviewing] = useState("");

  const loadedQuery = useRef("");
  const [total, setTotal] = useState<number>();
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [filters, setFilters] = useState<{ models: string[]; analysis_statuses: string[] }>({models: [], analysis_statuses: []});

  useEffect(() => {
    if (reportId) return;
    const controller = new AbortController();
    setMessage("");
    setLoading(true);
    const params = new URLSearchParams({summary_only: "true", evidence_check: "deferred", limit: String(pageSize), offset: String(offset)});
    if (taskType) params.set("task_type", taskType);
    if (model) params.set("model", model);
    if (analysis) params.set("analysis_status", analysis);
    if (query) params.set("query", query);
    if (owner === "mine") params.set("mine", "true");
    const path = `/reports?${params}`;
    if (loadedQuery.current !== path) {
      setRows([]);
      setTotal(undefined);
      setNextOffset(null);
    }
    // StrictMode may clean up this effect in the same turn, before a read is needed.
    queueMicrotask(async () => {
      if (controller.signal.aborted) return;
      try {
        const page = await apiGetPage<Report[]>(path, controller.signal);
        if (controller.signal.aborted) return;
        if (page.total != null && offset > 0 && offset >= page.total) {
          setOffset(Math.max(0, Math.ceil(page.total / pageSize) - 1) * pageSize);
          return;
        }
        loadedQuery.current = path;
        setRows(page.data);
        setTotal(page.total ?? undefined);
        setNextOffset(page.next_offset);
        if (page.filters) setFilters(page.filters);
      } catch {
        if (!controller.signal.aborted) setMessage("报告目录加载失败。");
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    });
    return () => controller.abort();
  }, [refresh, reportId, taskType, model, analysis, query, owner, offset, pageSize]);


  if (reportId) {
    return (
      <ReportView
        key={reportId}
        id={reportId}
        go={(path) => {
          if (path === "reports") window.location.hash = "reports";
          else if (path.startsWith("report/")) open(path.slice(7));
        }}
      />
    );
  }

  const review = async (row: Report) => {
    const decision = reviewDecision(row.review_status, row.validity, row.summary.failed_samples);
    if (!decision) return;
    setReviewing(row.id);
    setMessage("");
    try {
      await apiPost(`/reports/${row.id}/review`, decision);
      setRefresh((value) => value + 1);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "审核状态更新失败");
    } finally {
      setReviewing("");
    }
  };
  return (
    <div className="stack report-catalog" data-testid="real-report-catalog">
      <section className="card table-card">
        <div className="report-toolbar" role="region" aria-label="报告筛选">
          <h2>{query || taskType || model || analysis || owner === "mine" ? "筛选结果" : "全部报告"} <span className="badge">{total ?? "…"}</span></h2>
          <label className="report-search">
            <Search size={15} aria-hidden="true" />
            <input aria-label="搜索报告或任务" placeholder="搜索报告或任务" value={query}
              onChange={event => { setOffset(0); setQuery(event.target.value); }} />
          </label>
          <label className="select-field"><span>创建人</span>
            <select aria-label="报告创建人筛选" value={owner} onChange={event => { setOffset(0); setOwner(event.target.value); }}>
              <option value="all">所有人</option><option value="mine">只看我</option>
            </select>
          </label>
          <label className="select-field"><span>任务类型</span>
            <select value={taskType} onChange={event => { setOffset(0); setTaskType(event.target.value); }}>
              <option value="">全部</option><option value="accuracy">精度</option><option value="performance">性能</option><option value="other">其他</option>
            </select>
          </label>
          <label className="select-field"><span>模型</span>
            <select value={model} onChange={event => { setOffset(0); setModel(event.target.value); }}>
              <option value="">全部模型</option>
              {[...new Set([...filters.models, ...(model ? [model] : [])])].map(value => <option key={value}>{value}</option>)}
            </select>
          </label>
          <label className="select-field report-analysis-filter"><span>分析状态</span>
            <select value={analysis} onChange={event => { setOffset(0); setAnalysis(event.target.value); }}>
              <option value="">全部分析状态</option>
              {[...new Set([...filters.analysis_statuses, ...(analysis ? [analysis] : [])])].map(value => <option key={value} value={value}>{analysisLabel(value)}</option>)}
            </select>
          </label>
          <button onClick={() => setRefresh(value => value + 1)}><RefreshCw size={14} />刷新</button>
        </div>
        <p className="muted">打开详情时校验证据。</p>
        {(message || loading) && <p role="status">{message || "报告加载中…"}</p>}
        <div className="table-wrap">
          <table className="reports-table">
            <thead>
              <tr>
                <th>报告 / 任务</th><th>模型 / 数据集</th><th>结果覆盖</th><th className="report-accuracy">归档准确率</th>
                <th>报告 / 分析状态</th><th>有效历史</th><th>创建人</th><th>创建时间</th><th>更新时间</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(row => <CatalogRow key={row.id} row={row} busy={!!reviewing || loading} open={open} review={review} />)}
            </tbody>
          </table>
          {!loading && !rows.length && !message && (
            <div className="empty">没有符合条件的报告。</div>
          )}
        </div>
      </section>

      <ListPagination total={loading || message ? undefined : total} label="报告" offset={offset} nextOffset={nextOffset} pageSize={pageSize} onOffsetChange={setOffset} onPageSizeChange={setPageSize} disabled={loading} />
    </div>
  );
}
