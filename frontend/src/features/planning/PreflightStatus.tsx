import type { components } from "../../shared/types/api";
import { duration, ElapsedTime } from "./PlanEstimate";
import { preflightStages, type PreflightProgress } from "./PreflightNodes";
import type { JobRead } from "./usePlanningJobStatus";

const waiting = {
  awaiting_worker: "等待预检 Worker 领取",
  host_capacity: "等待主机预检名额",
  matching_check: "等待相同配置的预检结果",
  worker_offline: "未检测到预检 Worker",
  cleanup_pending: "等待清理确认",
} satisfies Record<components["schemas"]["PreflightQueue"]["reason"], string>;
type JobStatus = components["schemas"]["JobStatus"];
export type PreflightStatusFields = Pick<JobStatus, "id" | "state" | "queue" | "started_at">
  & Partial<Pick<JobStatus, "created_at" | "updated_at">>;

export function PreflightStatus({ job, read }: {
  job: PreflightStatusFields & { result?: { preflight_progress?: PreflightProgress } }; read?: JobRead;
}) {
  const active = ["pending", "running"].includes(job.state);
  const events = job.result?.preflight_progress?.events ?? [];
  const started = job.started_at ?? events.find(event => event.stage === "started")?.at;
  const terminalStart = started ?? job.created_at;
  const latest = events.at(-1);
  const queue = active ? job.queue : null;
  const occupied = queue?.reason === "host_capacity" && queue.host_in_use != null && queue.host_limit != null
    ? ` · ${queue.host_in_use}/${queue.host_limit} 已占用` : "";
  return <>
    {queue && <small>{waiting[queue.reason]}{occupied}</small>}
    {queue?.reason === "cleanup_pending" && queue.worker_online === false &&
      <small>{waiting.worker_offline}</small>}
    {!queue && job.state === "running" && latest && <small>{preflightStages[latest.stage]}</small>}
    {job.created_at && started &&
      <small>排队耗时 {duration((Date.parse(started) - Date.parse(job.created_at)) / 1000)}</small>}
    {!started && job.state === "pending" && job.created_at &&
      <ElapsedTime label="排队耗时" prefix="排队耗时" startedAt={job.created_at} />}
    {started && active && <ElapsedTime label="检查耗时" prefix="检查耗时" startedAt={started} />}
    {!active && job.updated_at && terminalStart &&
      <small>{started ? "检查耗时" : "总耗时"} {duration((Date.parse(job.updated_at) - Date.parse(terminalStart)) / 1000)}</small>}
    {read?.failed && <small role="alert">预检状态暂不可读，正在重试。{read.lastSuccess
      ? `最近成功刷新 ${new Date(read.lastSuccess).toLocaleTimeString("zh-CN", { hour12: false })}`
      : "尚未取得进度。"}</small>}
  </>;
}
