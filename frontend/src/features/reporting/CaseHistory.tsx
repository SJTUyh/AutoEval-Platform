import { ReportHint } from "./ReportHint";
import type { components } from "../../shared/types/api";
import { formatDuration, formatScore } from "../../shared/format";
import { TableWrap } from "../../shared/ui/TableWrap";
import { PageNumbers } from "../../shared/ui/PageNumbers";
import { createPortal } from "react-dom";
import { useEffect, useRef, useState } from "react";
import { ArrowUpRight, CircleAlert, FileCheck2, Workflow } from "lucide-react";
import { apiGet, apiGetPage, apiPost } from "../../shared/api";
import { UnifiedOutputSummary } from "./UnifiedOutputSummary";

type ToolMetadata = {
  score?: number | null;
  tool_started_at: string | null;
  tool_finished_at: string | null;
  duration_sec: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  diagnostics: string[];
  status: string;
};
type Attempt = {
  metadata_provenance?: {kind: string; report_id: string; archive_sha256: string} | null;
  recovered_evidence?: unknown;
  provenance?: unknown;
  id: string;
  dataset_key: string;
  sample_id: string;
  attempt_no: number;
  state: string;
  error_code: string | null;
  trace_status?: string;
  trace_url?: string | null;
  trace_content_mode?: "structural" | "full" | null;
  evidence_available: boolean;
  evidence_sha256: string | null;
  created_at: string;
  finished_at: string | null;
  tool_metadata?: ToolMetadata | null;
};
type CaseTarget = components["schemas"]["CaseTarget"];
const caseKey = (row: CaseTarget) => JSON.stringify([row.dataset_key, row.sample_id]);

type Query = { run: string; sample: string; state: string; offset: number; size: number };

const time = (value: string | null) => value && !Number.isNaN(Date.parse(value)) ? new Date(value).toLocaleString("zh-CN") : "—";
const STATUS: Record<string, { label: string; tone: string }> = {
  succeeded: { label: "执行成功", tone: "passed" },
  failed: { label: "执行失败", tone: "error" },
  started: { label: "执行中 / 待查证", tone: "running" },
};
const errorCategories: Record<string, string> = {
  DEEPSWE_VERIFIER_APPLY_FAILED: "评分无效：验证器未能应用补丁",
  UPSTREAM_TIMEOUT: "上游请求超时",
  UPSTREAM_EXECUTION_FAILURE: "上游执行失败",
};
const traceLabels: Record<string, string> = {
  pending: "等待导入", failed: "导入失败", missing: "缺少轨迹", disabled: "Langfuse 未配置",
  unsupported: "暂不支持", imported: "已导入",
};
const caseScore = (metadata?: ToolMetadata | null) => typeof metadata?.score === "number" && Number.isFinite(metadata.score) ? formatScore(metadata.score) : "未提供评分";

function attemptDuration(seconds: number | null | undefined, taskView: boolean, missing: string) {
  if (seconds == null) return missing;
  return taskView ? formatDuration(seconds, true) : `${seconds} 秒`;
}

export function CaseHistory({ initialRun = "", datasets = [], fixedDataset, taskView = false, hasOutcome = false, filterRequest, showPending, onRetry, onBatchRetry }: {
  initialRun?: string;
  datasets?: string[];
  fixedDataset?: string;
  taskView?: boolean;
  hasOutcome?: boolean;
  filterRequest?: { dataset: string; state: string };
  showPending?: boolean;
  onBatchRetry?: (cases: CaseTarget[]) => void;
  onRetry?: (datasetKey: string, sampleId: string) => void;
}) {
  const [checked, setChecked] = useState<Map<string, CaseTarget>>(() => new Map());
  const [datasetFilter, setDataset] = useState("");
  const dataset = fixedDataset ?? datasetFilter;
  const [revision, setRevision] = useState("");
  const [revisions, setRevisions] = useState<{id: string; dataset_key: string; created_at: string}[]>([]);
  useEffect(() => {
    setRevision(""); setRevisions([]);
    if (!initialRun) return;
    const c = new AbortController();
    apiGet<{id: string; dataset_key: string; created_at: string}[]>(`/runs/${initialRun}/result-revisions`, c.signal)
      .then(items => { if (!c.signal.aborted) setRevisions(fixedDataset ? items.filter(item => item.dataset_key === fixedDataset) : items); })
      .catch(() => {});
    return () => c.abort();
  }, [initialRun, fixedDataset]);
  const [pending, setPending] = useState<components["schemas"]["FollowUpPreview"]["samples"]>([]);
  const [pendingError, setPendingError] = useState(false);
  useEffect(() => {
    if (!showPending) return;
    const controller = new AbortController();
    apiGet<components["schemas"]["FollowUpPreview"]>(`/evaluation-tasks/${encodeURIComponent(initialRun)}/resume-preview`, controller.signal)
      .then(preview => setPending(preview.samples.filter(row => !row.has_attempts)))
      .catch(() => { if (!controller.signal.aborted) setPendingError(true); });
    return () => controller.abort();
  }, [initialRun, showPending]);
  const evidenceDialog = useRef<HTMLDialogElement>(null);
  const [run, setRun] = useState(initialRun);
  const [stateFilter, setStateFilter] = useState("");
  const [sample, setSample] = useState("");
  const [pageSize, setPageSize] = useState(20);
  const [query, setQuery] = useState<Query | null>(null);
  const [rows, setRows] = useState<Attempt[]>([]);
  const [next, setNext] = useState<number | null>(null);
  const [total, setTotal] = useState<number | null>(null);
  const [selected, setSelected] = useState<Attempt | null>(null);
  const [evidence, setEvidence] = useState<unknown>(null);
  const [message, setMessage] = useState("");



  useEffect(() => {
    if (initialRun) {
      setRun(initialRun);
      setQuery({ run: initialRun, sample: "", state: "", offset: 0, size: pageSize });
    }
  }, [initialRun]);

  useEffect(() => {
    if (!query) return;
    const controller = new AbortController();
    setRows([]); setNext(null); setTotal(null); setSelected(null); setEvidence(null); setMessage("正在查询历史…");
    const parts = [`limit=${query.size}`, `offset=${query.offset}`];
    parts.push(`evidence_version=${revision === "original" ? "original" : "current"}`);
    if (taskView) parts.push("prioritize_retries=true");
    if (dataset) parts.push(`dataset_key=${encodeURIComponent(dataset)}`);
    if (query.sample) parts.push(`sample_id=${encodeURIComponent(query.sample)}`);
    if (query.state) parts.push(`state=${encodeURIComponent(query.state)}`);
    apiGetPage<Attempt[]>(`/runs/${encodeURIComponent(query.run)}/${revision && revision !== "original" ? `result-revisions/${revision}/cases` : "case-executions"}?${parts.join("&")}`, controller.signal)
      .then((page) => {
        setRows(page.data); setNext(page.next_offset); setTotal(page.total ?? null);
        setMessage(
          page.data.length
            ? (taskView ? "" : `已加载 ${page.data.length} 条执行记录`)
            : query.state || query.sample
              ? "没有符合筛选条件的执行记录。"
              : "该运行暂无 case 执行记录。"
        );
      })
      .catch((error) => {
        if (!controller.signal.aborted) setMessage(error instanceof Error ? error.message : "历史查询失败");
      });
    return () => controller.abort();
  }, [query, dataset, revision, taskView]);

  function resetFilters(nextDataset: string, nextState: string) {
    setChecked(new Map());
    setDataset(nextDataset);
    setStateFilter(nextState);
    setSample("");
    setRevision("");
    setQuery({ run: initialRun, sample: "", state: nextState, offset: 0, size: pageSize });
  }
  useEffect(() => {
    if (filterRequest) resetFilters(filterRequest.dataset, filterRequest.state);
  }, [filterRequest]);

  const applyState = (value: string) => {
    setStateFilter(value);
    if (!initialRun) return;
    setQuery({ run: initialRun, sample: sample.trim(), state: value, offset: 0, size: pageSize });
  };
  const changeSize = (value: number) => {
    setPageSize(value);
    if (query) setQuery({ ...query, offset: 0, size: value });
  };

  useEffect(() => {
    if (!selected) return;
    if (selected.recovered_evidence) {
      setEvidence({ recovered_evidence: selected.recovered_evidence, provenance: selected.provenance });
      return;
    }
    if (!selected.evidence_available) return;
    const controller = new AbortController();
    apiGet<unknown>(`/case-executions/${selected.id}/evidence?evidence_version=${revision === "original" ? "original" : "current"}`, controller.signal)
      .then(data => { if (!controller.signal.aborted) setEvidence(data); })
      .catch(error => {
        if (!controller.signal.aborted) setEvidence({ message: error instanceof Error ? error.message : "证据读取失败" });
      });
    return () => controller.abort();
  }, [selected, revision]);

  const dialogOpen = Boolean(selected && (taskView || evidence !== null));
  useEffect(() => {
    if (dialogOpen) evidenceDialog.current?.showModal();
  }, [dialogOpen]);

  const openEvidence = (row: Attempt) => { setEvidence(null); setSelected(row); };
  const pendingRows = pending.filter(row => (!dataset || row.dataset_key === dataset)
    && (!query?.sample || row.sample_id === query.sample));
  const detail = evidence && typeof evidence === "object" ? (evidence as Record<string, unknown>) : null;
  const meta = selected?.tool_metadata ?? null;
  const page = query ? Math.floor(query.offset / query.size) + 1 : 1;
  const visiblePending = showPending && !query?.state && !revision ? pendingRows : [];
  const combinedTotal = total === null ? null : total + visiblePending.length;
  const pendingPage = query && total !== null
    ? visiblePending.slice(Math.max(0, query.offset - total), Math.max(0, query.offset + query.size - total))
    : [];
  const nextPage = query && combinedTotal !== null && query.offset + query.size < combinedTotal
    ? query.offset + query.size : next;
  const pages = combinedTotal !== null ? Math.max(1, Math.ceil(combinedTotal / (query?.size ?? pageSize))) : null;

  const visibleCases = [...rows, ...pendingPage];
  function selectCases(cases: CaseTarget[], include: boolean) {
    setChecked(previous => {
      const next = new Map(previous);
      for (const {dataset_key, sample_id} of cases) {
        const target = {dataset_key, sample_id};
        if (include) next.set(caseKey(target), target);
        else next.delete(caseKey(target));
      }
      return next;
    });
  }
  function selectionCell(row: CaseTarget) {
    return onBatchRetry && <td><input type="checkbox" aria-label={`选择 ${row.dataset_key} · ${row.sample_id}`}
      checked={checked.has(caseKey(row))} onChange={event => selectCases([row], event.target.checked)} /></td>;
  }

  function sampleCell(row: CaseTarget) {
    if (!taskView) return <td><b>{row.dataset_key}</b><small>{row.sample_id}</small></td>;
    return <td className="run-sample-id"><b>{row.sample_id}</b>
      {!dataset && datasets.length !== 1 && <span>{row.dataset_key}</span>}</td>;
  }

  const toolbar = (
    <div className="filters case-toolbar">
      {revisions.length > 0 && <label>证据版本 <select aria-label="Case证据版本" value={revision} onChange={e => {
        const state = stateFilter === "current_errors" ? "" : stateFilter;
        setRevision(e.target.value); setStateFilter(state); setChecked(new Map());
        setQuery(q => q ? {...q, state, offset: 0} : q);
      }}><option value="">当前有效证据（含已核验恢复）</option><option value="original">原始归档（历史记录）</option>{revisions.map(r => <option key={r.id} value={r.id}>{r.dataset_key} · 恢复归档 · {time(r.created_at)}</option>)}</select></label>}
      {(datasets.length > 1 || (taskView && dataset)) && <label>数据集 <select aria-label="Case数据集筛选" value={dataset} onChange={e => { setDataset(e.target.value); setQuery(q => q ? {...q, offset: 0} : q); }}><option value="">全部数据集</option>{datasets.map(d => <option key={d} value={d}>{d}</option>)}</select></label>}
      {!initialRun && <label>运行ID <input aria-label="回溯运行ID" value={run} onChange={(event) => setRun(event.target.value)} /></label>}
      <label>{taskView ? "样本 ID" : "样本ID（可选）"} <input aria-label="回溯样本ID" value={sample} onChange={(event) => setSample(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter" && run.trim()) setQuery({ run: run.trim(), sample: sample.trim(), state: stateFilter, offset: 0, size: pageSize }); }} /></label>
      <label>执行状态 <select aria-label="Case执行状态筛选" value={stateFilter} onChange={(event) => { if (event.target.value === "current_errors") resetFilters(dataset, "current_errors"); else applyState(event.target.value); }}><option value="">全部尝试</option>{hasOutcome && !revision && <option value="current_errors">当前报告异常 Case</option>}<option value="succeeded">执行成功</option><option value="failed">执行失败</option><option value="started">执行中 / 待查证</option></select></label>
      {!initialRun && <button type="button" disabled={!run.trim()} onClick={() => setQuery({ run: run.trim(), sample: sample.trim(), state: stateFilter, offset: 0, size: pageSize })}>查询case历史</button>}
      {initialRun && <button type="button" onClick={() => setQuery({ run: initialRun, sample: sample.trim(), state: stateFilter, offset: 0, size: pageSize })}>筛选</button>}
      {taskView && (dataset || stateFilter || sample || revision || query?.sample) && <button className="link" onClick={() => resetFilters("", "")}>清除筛选</button>}
      {onBatchRetry && checked.size > 0 && <div className="inline run-batch-actions">
        <span>已选 {checked.size} 项</span><button onClick={() => onBatchRetry([...checked.values()])}>批量重试</button>
        <button className="link" onClick={() => setChecked(new Map())}>清空选择</button>
      </div>}
    </div>
  );

  const body = (
    <>
      <div className="case-history-heading">
        <div>{taskView ? <h2>样本执行记录</h2> : <h3>样本执行记录 <ReportHint label="样本记录">每次尝试分别保留执行状态、评分与证据。缺少评分时显示未提供。</ReportHint></h3>}</div>
        {taskView && toolbar}
        {!taskView && rows.some(row => row.trace_url) && <span className="case-trace-hint"><Workflow size={15} aria-hidden="true" />在新标签页查看 Agent 轨迹</span>}
      </div>
      {initialRun && !taskView && <UnifiedOutputSummary runId={initialRun} compact />}
      {rows.some(row => row.trace_status === "failed") && <button type="button" onClick={async () => {
        try {
          await apiPost(`/runs/${query?.run}/traces/retry`, {});
          setMessage("Trace 导入已重新排队，请刷新查看状态");
          setQuery(current => current ? {...current} : current);
        } catch { setMessage("Trace 重试失败"); }
      }}>重试失败的 Trace 导入</button>}
      {rows.some(row => row.trace_status === "pending") && <small>Trace 正在等待导入，刷新可查看最新状态</small>}
      {!taskView && toolbar}
      {(!taskView || (message && !pendingPage.length)) && <p className="case-history-message" role="status">
        {pendingPage.length ? `已加载 ${rows.length} 条执行记录 · ${pendingPage.length} 个无执行记录的样本` : message}
      </p>}
      {(rows.length > 0 || pendingPage.length > 0) && (
        <TableWrap data-testid="case-attempts">
          <table className="case-attempt-table">
            <thead><tr>{onBatchRetry && <th><input type="checkbox" aria-label="选择本页 Case"
              checked={visibleCases.length > 0 && visibleCases.every(row => checked.has(caseKey(row)))}
              onChange={event => selectCases(visibleCases, event.target.checked)} /></th>}<th>{taskView ? "样本 ID" : "数据集 / 样本"}</th><th>尝试</th><th>执行状态</th><th>得分</th>{!taskView && <th>创建时间</th>}<th>耗时</th>{!taskView && <th>Token（入 / 出）</th>}<th>证据与轨迹</th>{onRetry && <th>重试</th>}</tr></thead>
            <tbody>{rows.map((row) => {
              const status = STATUS[row.state] ?? { label: "待确认", tone: "pending" };
              return (
                <tr key={row.id}>
                  {selectionCell(row)}
                  {sampleCell(row)}
                  <td>第 {row.attempt_no} 次</td>
                  <td>
                    <span className={`case-status ${status.tone}`}>{taskView && row.state === "failed" && <CircleAlert size={14} aria-hidden="true" />}{status.label}</span>
                    {row.error_code && <small className="case-cell-note">{errorCategories[row.error_code] ?? row.error_code}</small>}
                  </td>
                  <td>{caseScore(row.tool_metadata)}{row.metadata_provenance && <small className="muted">恢复评分已核验</small>}</td>
                  {!taskView && <td>{time(row.created_at)}</td>}
                  <td className={taskView ? "run-sample-duration" : undefined}>{attemptDuration(row.tool_metadata?.duration_sec, taskView, "未采集")}</td>
                  {!taskView && <td>{row.tool_metadata ? row.tool_metadata.input_tokens == null && row.tool_metadata.output_tokens == null ? "未采集" : `${row.tool_metadata.input_tokens ?? "未采集"} / ${row.tool_metadata.output_tokens ?? "未采集"}` : "未采集"}</td>}
                  <td className="case-evidence-cell">
                    <div className="case-evidence-actions">
                      <button className="case-evidence-button" type="button" disabled={!taskView && !row.evidence_available} aria-label={`查看第${row.attempt_no}次${taskView && !row.evidence_available ? "尝试详情" : "证据"}`} onClick={() => openEvidence(row)}><FileCheck2 size={14} aria-hidden="true" />{taskView && !row.evidence_available ? "尝试详情" : "查看证据"}</button>
                      {row.trace_url && <a className="case-trace-button" href={row.trace_url} target="_blank" rel="noopener noreferrer" title="在新标签页查看本次执行的 Agent 轨迹">查看 Trace<ArrowUpRight size={14} aria-hidden="true" /></a>}
                    </div>
                    {!taskView && <small className="case-evidence-note">{row.trace_url ? row.trace_content_mode === "full" ? "正文轨迹已导入" : "轨迹已导入" : {pending: "Trace 等待导入", failed: "Trace 导入失败", missing: "缺少轨迹", disabled: "Langfuse 未配置", unsupported: "暂不支持 Trace"}[row.trace_status ?? "unsupported"]}<span aria-hidden="true"> · </span>{row.evidence_available ? "证据已校验" : "证据尚未归档"}</small>}
                  </td>
                  {onRetry && <td><button type="button" onClick={() => onRetry(row.dataset_key, row.sample_id)}>重试此 Case</button></td>}
                </tr>
              );
            })}
            {pendingPage.map(row => <tr key={caseKey(row)}>
              {selectionCell(row)}
              {sampleCell(row)}
              <td>—</td>
              <td><span className="case-status pending">{row.category === "remaining" ? "待执行" : "待核对"}</span></td>
              <td>—</td>{!taskView && <td>—</td>}<td>—</td>{!taskView && <td>—</td>}<td>—</td>
              {onRetry && <td><button type="button" onClick={() => onRetry(row.dataset_key, row.sample_id)}>重试此 Case</button></td>}
            </tr>)}</tbody>
          </table>
        </TableWrap>
      )}
      {pendingError && <p role="status">未能读取清单中缺少执行记录的样本。</p>}
      {query && (
        <div className="pagination" aria-label="Case 列表分页">
          <span>{combinedTotal !== null ? `共 ${combinedTotal} 条 · 第 ${page} / ${pages} 页` : `第 ${page} 页`}</span>
          <label className="pagination-page-size"><span>每页</span><select aria-label="每页条数" value={pageSize} onChange={(event) => changeSize(Number(event.target.value))}>{[20, 50, 100].map((size) => <option key={size} value={size}>{size} 条</option>)}</select></label>
          <button disabled={query.offset === 0} onClick={() => setQuery({ ...query, offset: Math.max(0, query.offset - query.size) })}>上一页</button>
          <PageNumbers current={page} total={pages ?? (nextPage !== null ? page + 1 : page)} onChange={(value) => setQuery({ ...query, offset: (value - 1) * query.size })} />
          <button disabled={nextPage === null} onClick={() => { if (nextPage !== null) setQuery({ ...query, offset: nextPage }); }}>下一页</button>
        </div>
      )}
      {dialogOpen && selected && createPortal(
        <dialog ref={evidenceDialog} className="management-drawer" aria-label="Case 执行证据" onCancel={() => setSelected(null)}>
          <header className="spread"><h2>第 {selected?.attempt_no ?? "—"} 次{selected.evidence_available ? "执行证据" : "尝试详情"}</h2><button onClick={() => setSelected(null)}>关闭</button></header>
          {!selected.evidence_available ? <p role="status">证据尚未归档。</p>
            : evidence === null ? <p role="status">正在读取证据…</p>
            : detail && "message" in detail ? <p role="alert">{String(detail.message)}</p>
            : <p>证据已核验。</p>}
          {selected && (
            <dl className="detail-properties">
              <div><dt>数据集 / 样本</dt><dd>{selected.dataset_key} / {selected.sample_id}</dd></div>
              <div><dt>执行状态</dt><dd>{(STATUS[selected.state] ?? { label: "待确认" }).label}</dd></div>
              <div><dt>得分</dt><dd>{caseScore(meta)}</dd></div>
              <div><dt>{taskView ? "错误码" : "错误类别"}</dt><dd>{selected.error_code || "无执行错误"}</dd></div>
              {taskView && <div><dt>创建时间</dt><dd>{time(selected.created_at)}</dd></div>}
              {taskView && selected.trace_status && <div><dt>轨迹</dt><dd>{traceLabels[selected.trace_status] ?? selected.trace_status}</dd></div>}
              <div><dt>工具状态</dt><dd>{meta?.status || "—"}</dd></div>
              <div><dt>工具时间</dt><dd>{time(meta?.tool_started_at ?? null)} → {time(meta?.tool_finished_at ?? null)}</dd></div>
              <div><dt>工具耗时</dt><dd>{attemptDuration(meta?.duration_sec, taskView, "—")}</dd></div>
              <div><dt>Token</dt><dd>输入 {meta?.input_tokens ?? "未采集"} / 输出 {meta?.output_tokens ?? "未采集"}</dd></div>
              <div><dt>证据 SHA-256</dt><dd className="mono" title={selected.evidence_sha256 ?? ""}>{selected.evidence_sha256 ?? "—"}</dd></div>
            </dl>
          )}
          {selected?.error_code && <p className="notice">该次尝试存在执行异常。请检查服务连通性、资源环境及本次证据；结果未知时勿重复提交。</p>}
          {(meta?.diagnostics?.length ?? 0) > 0 && <p className="muted">诊断：{meta?.diagnostics.join("、")}</p>}
          {detail && !("message" in detail) && (
            <>
              <h3>模型输入</h3>
              <pre className="snapshot" style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{detail.prompt == null ? "原始输入未采集" : String(detail.prompt) || "（输入为空）"}</pre>
              <h3>模型响应</h3>
              <pre className="snapshot" style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{detail.response == null ? "原始响应未采集" : String(detail.response) || "（响应为空）"}</pre>
              {detail.native_evidence != null && <p className="muted">输入与响应来自已校验的原生预测归档，原始执行证据及评分保持不变。</p>}
            </>
          )}
          {evidence !== null && <details>
            <summary>完整证据与标识</summary>
            <pre className="snapshot" data-testid="case-evidence">{JSON.stringify(evidence, null, 2)}</pre>
          </details>}
        </dialog>, document.body)}
    </>
  );
  return initialRun ? (
    <section className="stack case-history">{body}</section>
  ) : (
    <details className="diagnostic-tasks case-history"><summary>Case 执行历史</summary>{body}</details>
  );
}
