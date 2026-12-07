import { useEffect, useState, type ReactNode } from "react";
import { ChevronRight, ClipboardList, FileText, type LucideIcon } from "lucide-react";
import { apiGet } from "../shared/api";
import { reportValidity, taskStatus, type StatusView } from "../shared/status";
import { Badge } from "../shared/ui/Badge";
import { formatTime, runLink } from "../features/evaluation/logic";
import type { Run } from "../features/evaluation/types";
import type { Report } from "../features/reporting/ReportView";

function RecentList<T extends { id: string }>({ title, href, path, empty, render }: {
  title: string;
  href: string;
  path: string;
  empty: string;
  render: (item: T) => ReactNode;
}) {
  const [rows, setRows] = useState<T[]>();
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    apiGet<T[]>(path, controller.signal)
      .then(items => { if (!controller.signal.aborted) setRows(items); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [path, attempt]);

  return <section className="card" aria-label={title}>
    <div className="overview-list-heading">
      <h2>{title}</h2>
      <a className="link" href={href}>查看全部 <ChevronRight size={14} aria-hidden="true" /></a>
    </div>
    {failed ? <div className="empty">
      <p role="status">{title}读取失败。</p>
      <button type="button" onClick={() => { setFailed(false); setAttempt(value => value + 1); }}>重试</button>
    </div> : rows?.length ? <ul className="overview-records">
      {rows.map(item => <li key={item.id}>{render(item)}</li>)}
    </ul> : <p role="status" className="empty">{rows ? empty : `正在读取${title}…`}</p>}
  </section>;
}

const badgeTone = { neutral: "neutral", info: "purple", success: "green", warning: "orange", error: "orange" };

function RecordLink({ href, name, status, details, created, icon: Icon }: {
  href: string;
  name: string;
  status: StatusView;
  details: string;
  created: string;
  icon: LucideIcon;
}) {
  return <a className="recent-report" href={href}>
    <span className="report-file"><Icon size={20} aria-hidden="true" /></span>
    <span className="record-label">
      <b>{name}</b>
      <small>{details && `${details} · `}<time dateTime={created}>{formatTime(created)}</time></small>
    </span>
    <Badge tone={badgeTone[status.tone]}>{status.label}</Badge>
    <ChevronRight size={15} aria-hidden="true" />
  </a>;
}

const reportTypes = { accuracy: "精度测评", performance: "性能测评", other: "其他测评" };

function scopeLabel(scope?: string) {
  return scope === "full" ? "全量" : scope === "lite" ? "Lite" : scope;
}

function ReportLink({ report }: { report: Report }) {
  const { summary } = report;
  const datasets = summary?.dataset_results?.map(item =>
    [item.dataset_key, scopeLabel(item.summary?.subset_scope ?? summary.subset_scope)].filter(Boolean).join(" · ")
  ).filter(Boolean).join("、");
  const details = [
    report.task_type && reportTypes[report.task_type],
    datasets || report.dataset_key,
    !datasets && scopeLabel(summary?.subset_scope),
  ].filter(Boolean).join(" · ");
  return <RecordLink icon={FileText} href={`#report/${report.id}`} name={report.remote_model || `报告 ${report.id.slice(0, 8)}`}
    status={reportValidity(report.validity)} details={details} created={report.created_at} />;
}

export function RecentReports() {
  return <RecentList<Report> title="最近测评报告" href="#reports" path="/reports?summary_only=true&evidence_check=deferred&limit=3&offset=0"
    empty="暂无已归档报告。" render={report => <ReportLink report={report} />} />;
}

export function RecentTasks() {
  return <RecentList<Run> title="最近任务" href="#tasks" path="/evaluation-tasks?limit=3&offset=0&include_test=false"
    empty="暂无测评任务。" render={run => <RecordLink icon={ClipboardList} href={runLink(run.id)}
      name={run.remote_model || `任务 ${run.id.slice(0, 8)}`} status={taskStatus(run.state)}
      details={run.datasets?.join("、") || ""} created={run.created_at} />} />;
}
