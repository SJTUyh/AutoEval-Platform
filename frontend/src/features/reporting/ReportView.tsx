import { reviewDecision } from "./reportReview";
import { formatAccuracy, formatScore } from "../../shared/format";
import { ReportHint } from "./ReportHint";
import { validityLabels } from "../../shared/status";
import { ArrowRight } from "lucide-react";
import { PerformanceReport, type NativePerformance } from "./PerformanceReport";
import { type DatasetChartResult, ReportCharts } from "./ReportCharts";
import { CopyIdentifier } from "../../shared/ui/CopyIdentifier";
import { CaseHistory } from "./CaseHistory";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { AnalysisPanel } from "./AnalysisPanel";
import { BadcaseComparison } from "./BadcaseComparison";
import { apiGet, apiPost } from "../../shared/api";

type Summary = {
  performance?: NativePerformance;
  expected_samples: number;
  executed_attempts: number;
  successful_samples: number;
  failed_samples: number;
  missing_samples: number;
  accuracy: number | null;
  subset_scope: string;
  dataset_samples: number;
  metric_scope: string;
  metric_conversion?: string;
  scoring_status?: string;
};

type BaselineComparison = {
  comparison_kind?: string;
  attached_after_execution?: boolean;
  status: "matched" | "missing" | "incomparable";
  baseline_key: string | null;
  baseline_version: string | null;
  baseline_value: number | null;
  baseline_unit: string | null;
  baseline_direction: string | null;
  measured_value: number | null;
  difference: number | null;
};

export type Report = {
  task_type?: "accuracy" | "performance" | "other";
  dataset_key?: string;
  execution_kind?: string;
  dataset_concurrency?: number | null;
  dataset_results?: DatasetChartResult[];
  id: string;
  run_id: string;
  remote_model: string;
  validity: string;
  evidence_status: string;
  created_at: string;
  updated_at: string;
  created_by: string;
  created_by_name: string;
  summary: Summary & { dataset_results?: { dataset_key: string; summary: Summary & { validity?: string } }[] };
  sha256: string;
  snapshot_sha256: string;
  run_mode: string;
  execution_origin: string;
  gate_status: string;
  baseline_comparison: BaselineComparison;
  analysis_status: string;
  analysis_id: string | null;
  review_status: string;
  reviewed_by: string | null;
  reviewed_at: string | null;
  review_note: string | null;
};

const analysisLabels: Record<string, string> = {
  not_enabled: "未启用",
  not_queued: "待排队",
  queued: "排队中",
  running: "分析中",
  succeeded: "分析成功",
  failed: "分析失败",
  unresolved: "待查证",
};

function baselineValue(value: number | null, unit: string | null) {
  if (value == null) return "—";
  return `${formatScore(value)}${unit === "percent" ? "%" : unit ? ` ${unit}` : ""}`;
}

function evidenceText(value: unknown) {
  if (typeof value === "string") return value;
  return JSON.stringify(value, null, 2) ?? "—";
}

export function ReportView({ id, go }: { id: string; go: (path: string) => void }) {
  const [reload, setReload] = useState(0);
  const [report, setReport] = useState<Report | null>(null);
  const [datasetKey, setDatasetKey] = useState<string | null>(null);
  const [view, setView] = useState("总览");
  const [tab, setTab] = useState("结果分析");
  const [message, setMessage] = useState("");
  const [evidence, setEvidence] = useState<unknown>(null);
  const [evidenceRequested, setEvidenceRequested] = useState(false);
  const [evidenceOpen, setEvidenceOpen] = useState(false);
  const [identifiersOpen, setIdentifiersOpen] = useState(false);
  const [reviewError, setReviewError] = useState("");
  const [reviewing, setReviewing] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setDatasetKey(null);
    setView("总览");
    setReport(null);
    setMessage("");
    setTab("结果分析");
    setEvidence(null);
    setEvidenceRequested(false);
    setEvidenceOpen(false);
    apiGet<Report>(`/reports/${id}`, controller.signal)
      .then(setReport)
      .catch(() => {
        if (!controller.signal.aborted) setMessage("报告不存在或无法读取。");
      });
    return () => controller.abort();
  }, [id, reload]);

  useEffect(() => {
    if (!evidenceRequested) return;
    const controller = new AbortController();
    setMessage("");
    apiGet(`/reports/${id}/evidence`, controller.signal)
      .then(setEvidence)
      .catch(() => {
        if (!controller.signal.aborted) {
          setMessage("报告证据不可用或完整性校验失败；不能据此确认报告有效。");
        }
      });
    return () => controller.abort();
  }, [id, evidenceRequested]);

  useEffect(() => {
    if (!evidenceOpen) return;
    const prior = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const close = (event: KeyboardEvent) => {
      if (event.key === "Escape") setEvidenceOpen(false);
    };
    document.addEventListener("keydown", close);
    return () => {
      document.body.style.overflow = prior;
      document.removeEventListener("keydown", close);
    };
  }, [evidenceOpen]);

  if (!report) {
    return (
      <div className="stack report-workspace">
        <div className="report-navigation-bar">
          <button className="link back" onClick={() => go("reports")}>
            返回报告列表
          </button>
        </div>
        <section className="card">
          <p role="status">{message || "报告加载中…"}</p>{message && <button onClick={() => setReload((value) => value + 1)}>重新加载报告</button>}
        </section>
      </div>
    );
  }

  if (report.task_type === "performance") return <PerformanceReport report={report} back={() => go("reports")} />;

  const review = async () => {
    const decision = reviewDecision(report.review_status, report.validity, report.summary.failed_samples);
    if (!decision) return;
    setReviewing(true);
    setReviewError("");
    try {
      const result = await apiPost<{ review_status: string }>(
        `/reports/${report.id}/review`,
        decision,
      );
      setReport((current) =>
        current ? { ...current, review_status: result.review_status } : current,
      );
    } catch (error) {
      setReviewError(error instanceof Error ? error.message : "审核状态更新失败");
    } finally {
      setReviewing(false);
    }
  };
  const indexedDatasets = report.summary.dataset_results;
  const datasets: DatasetChartResult[] = report.dataset_results ?? indexedDatasets?.map(entry => ({
    ...entry, validity: entry.summary.validity ?? "unknown", evidence_status: "unavailable",
    baseline_comparison: report.baseline_comparison,
  })) ?? [{ ...report, dataset_key: report.dataset_key || "GPQA" }];
  const selected = datasets.find(dataset => dataset.dataset_key === datasetKey);
  const result = selected ?? report;
  const verified = report.evidence_status === "verified" && result.evidence_status === "verified";
  const summary = result.summary;
  const accuracyLabel = summary.metric_conversion === "verified_native_summary"
    ? "（AISBench 原生总分）"
    : result.validity === "partial" && verified && summary.accuracy != null &&
        (summary.metric_scope === "successful_samples_only" || !summary.metric_scope)
      ? "（仅成功样本）"
      : "";
  const scopeLabel = summary.subset_scope === "full" ? "全量" : summary.subset_scope === "lite" ? "Lite" : "未知";

  const baseline = result.baseline_comparison;
  const comparability = !verified ? "原始证据不可用，无法确认可比性" : baseline.status === "matched" ? "比较条件一致" : baseline.status === "missing" ? "未配置匹配基准" : "清单、工具版本或执行参数不一致";
  const coverage =
    result.validity === "complete"
      ? "complete"
      : result.validity === "partial"
        ? "partial"
        : "error";
  const difference =
    verified && baseline.status === "matched" && baseline.difference != null
      ? `${baseline.difference > 0 ? "+" : ""}${formatScore(baseline.difference)}${baseline.baseline_unit === "percent" ? "pp" : baseline.baseline_unit ? ` ${baseline.baseline_unit}` : ""}`
      : "—";

  return (
    <div className="stack report-workspace precision-report" data-testid="real-report-detail">
      <header className="precision-header">
        <div className="precision-title">
          <h1>测评报告</h1>
          <button className="report-id" aria-label={`报告标识与校验值 · ${report.id.slice(0, 8)}`}
            onClick={() => setIdentifiersOpen(true)}>{report.id.slice(0, 8)}</button>
          <span className={`report-validity-badge ${report.validity === "complete" ? "complete" : report.validity === "partial" ? "partial" : "error"}`}>{validityLabels[report.validity] || "待确认"}</span>
          {report.execution_origin === "simulation" && <span className="badge orange">模拟报告 · 不参与榜单</span>}
        </div>
        <div className="precision-actions">
          <span className="muted">有效历史 · {report.review_status === "approved" ? "已录入" : report.review_status === "revoked" ? "已撤销" : "未录入"}</span>
          <button onClick={review} disabled={reviewing || (report.review_status !== "approved" && (report.execution_origin !== "real" || report.evidence_status !== "verified" || !["partial", "complete"].includes(report.validity)))}>
            {report.review_status === "approved" ? "撤销有效历史" : "录入为有效历史"}
          </button>
          <a className="primary button" href={`#run/${report.run_id}`}>查看任务</a>
        </div>
      </header>
      <ManagementDrawer title="报告标识与校验值" hideTrigger open={identifiersOpen} onOpenChange={setIdentifiersOpen}>
        <dl className="report-identifiers">{[["报告 ID", report.id], ["报告 SHA-256", report.sha256], ["快照 SHA-256", report.snapshot_sha256]].map(([label, value]) =>
          <div key={label}><dt>{label}</dt><dd><code>{value}</code> <CopyIdentifier value={value} label={`复制${label}`} /></dd></div>)}</dl>
      </ManagementDrawer>
      {reviewError && <p role="alert" className="notice">{reviewError}</p>}
      {report.evidence_status !== "verified" && <p role="alert" className="notice" data-testid="report-evidence-health">报告证据不可用，成绩暂不可核验。</p>}
      {selected && <button className="link back" onClick={() => setDatasetKey(null)}>返回数据集结果</button>}
      {!selected && <section className="card restored-detail">
        <div className="tabs report-view-tabs" role="tablist" aria-label="报告视图">
          {["总览", "数据集结果", "智能分析", "Badcase 分析"].map((name) => (
            <button
              key={name}
              role="tab"
              aria-label={name}
              aria-selected={view === name}
              className={view === name ? "active" : ""}
              onClick={() => setView(name)}
            >
              {name}
              {name === "智能分析" && (
                <span className={`badge ${report.analysis_status === "succeeded" ? "green" : ["failed", "unresolved"].includes(report.analysis_status) ? "orange" : "neutral"}`}>
                  {analysisLabels[report.analysis_status] || "待确认"}
                </span>
              )}
            </button>
          ))}
        </div>
        {view === "总览" && <>
          <div className="execution-meta report-meta">
            <span>模型 <b>{report.remote_model}</b></span>
            <span>生成时间 <b>{new Date(report.created_at).toLocaleString("zh-CN")}</b></span>
            <span>运行方式 <b>{report.dataset_concurrency == null ? "待确认" : report.dataset_concurrency > 1 ? "并行" : "串行"} · 探索</b></span>
          </div>
          <ReportCharts report={report} datasets={datasets} />
        </>}
        {view === "数据集结果" && <section className="report-datasets-tab">
          <div className="table-wrap">
            <table>
              <thead><tr><th>数据集</th><th>覆盖</th><th>准确率</th><th>基线 <ReportHint label="基线">按数据集和测评条件匹配基线；只有口径可比且证据可核验时才显示差值。</ReportHint></th><th>百分点差值</th><th>操作</th></tr></thead>
              <tbody>{datasets.map(dataset => {
                const hasEvidence = report.evidence_status === "verified" && dataset.evidence_status === "verified";
                const comparison = dataset.baseline_comparison;
                return <tr key={dataset.dataset_key}>
                  <td>{dataset.dataset_key}</td>
                  <td>{dataset.summary.successful_samples ?? "—"}/{dataset.summary.expected_samples ?? "—"} · {validityLabels[dataset.validity] ?? dataset.validity}</td>
                  <td>{formatAccuracy(hasEvidence ? dataset.summary.accuracy : null)}</td>
                  <td>{baselineValue(comparison.baseline_value, comparison.baseline_unit)}</td>
                  <td>{hasEvidence && comparison.difference != null ? comparison.difference.toFixed(2) : "不可直接比较"}</td>
                  <td><button className="link" onClick={() => {
                    setTab("结果分析");
                    setDatasetKey(dataset.dataset_key);
                  }}>查看详情 <ArrowRight size={14} aria-hidden="true" /></button></td>
                </tr>;
              })}</tbody>
            </table>
          </div>
        </section>}
        {view === "智能分析" && <section className="report-analysis-view">
          <AnalysisPanel reportId={report.id} status={report.analysis_status} executionOrigin={report.execution_origin} onStatus={(state) => setReport((current) => current ? { ...current, analysis_status: state } : current)} />
        </section>}
        {view === "Badcase 分析" && <section className="report-badcase-view">
          <BadcaseComparison runId={report.run_id} go={go} embedded />
        </section>}
      </section>}

      {selected && <section className="card stack report-dataset-result restored-detail">
        <div className="spread">
          <div>
            <h2>{selected.dataset_key}</h2>
            <p className="muted">
              范围 {scopeLabel} · 有效样本 {summary.successful_samples ?? "—"} / {summary.expected_samples ?? "—"}
            </p>
          </div>
          <span className={`coverage ${coverage}`}>{validityLabels[selected.validity] ?? selected.validity}</span>
        </div>
        <div className="tabs">
          {["结果分析", "样本明细", "报告证据"].map((name) => (
            <button
              className={tab === name ? "active" : ""}
              key={name}
              onClick={() => setTab(name)}
            >
              {name}
            </button>
          ))}
        </div>

        {tab === "结果分析" ? (
          <>
            <div className="report-quality-metrics">
              <div>
                <span>准确率{accuracyLabel}</span>
                <strong>{formatAccuracy(verified ? summary.accuracy : null)}</strong>
              </div>
              <div>
                <span>成功 / 预期</span>
                <strong>
                  {summary.successful_samples ?? "—"}<small> / {summary.expected_samples ?? "—"}</small>
                </strong>
              </div>
              <div>
                <span>评分状态</span>
                <strong>{!verified ? "待核验" : summary.scoring_status === "succeeded" ? "评分完成" : summary.scoring_status === "failed" ? "评分失败" : "暂无评分"}</strong>
              </div>
            </div>

            <div data-testid="baseline-comparison">
              <h3>基准对比 <ReportHint label="基准对比">比较数据集、样本清单、工具版本和参数；差值采用基准指标的单位。</ReportHint></h3>
              {verified && baseline.status === "matched" ? <div className="table-wrap">
                <table>
                  <thead>
                    <tr><th>指标</th><th>实测值</th><th>基准值</th><th>差异</th><th>比较条件</th></tr>
                  </thead>
                  <tbody>
                    <tr>
                      <td>准确率<small>所选样本清单</small></td>
                      <td>{formatAccuracy(summary.accuracy)}</td>
                      <td>{baselineValue(baseline.baseline_value, baseline.baseline_unit)}</td>
                      <td>{difference}</td>
                      <td>{[baseline.baseline_key, baseline.baseline_version, baseline.baseline_direction].filter(Boolean).join(" · ") || "—"}</td>
                    </tr>
                  </tbody>
                </table>
              </div> : <p className="muted">{comparability}</p>}
            </div>

            <p className="muted report-local-analysis">
              <button className="link" onClick={() => { setDatasetKey(null); setView("智能分析"); }}>前往智能分析</button>
            </p>
          </>
        ) : tab === "样本明细" ? <CaseHistory initialRun={report.run_id}
          fixedDataset={report.dataset_results || indexedDatasets ? selected.dataset_key : undefined} /> : (
          <section>
            <p className="report-evidence-action">
              <button
                onClick={() => {
                  setEvidenceOpen(true);
                  if (!evidenceRequested) setEvidenceRequested(true);
                }}
              >
                读取并校验报告证据
              </button>
              <ReportHint label="报告证据">按需读取完整报告归档，后端校验通过后展示原始内容。</ReportHint>
            </p>
            <p role="status">{message}</p>
          </section>
        )}
      </section>}

      {evidenceOpen &&
        createPortal(
          <div className="case-drawer-backdrop" onClick={() => setEvidenceOpen(false)}>
            <section
              className="case-drawer"
              role="dialog"
              aria-modal="true"
              aria-label="报告证据详情"
              onClick={(event) => event.stopPropagation()}
            >
              <div className="spread">
                <h2>报告证据 · {report.id.slice(0, 8)}</h2>
                <button autoFocus onClick={() => setEvidenceOpen(false)}>关闭</button>
              </div>
              {evidence !== null ? (
                <pre className="snapshot" data-testid="real-report-evidence">
                  {evidenceText(evidence)}
                </pre>
              ) : (
                <p role="status">{message || "正在读取并校验报告证据…"}</p>
              )}
            </section>
          </div>,
          document.body,
        )}
    </div>
  );
}
